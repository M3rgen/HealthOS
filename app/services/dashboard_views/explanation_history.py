"""Batched version and exclusion metadata for the exact board inputs."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from re import fullmatch
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import String, case, cast, func, null, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.plugin_evidence_codec import HEX64, instant_text
from app.core.providers import APPLE, GOOGLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.eligibility import normalized_quarantined
from app.models.garmin import GarminRawRecord
from app.models.health import SleepSession, Steps
from app.models.identity_queries import in_force
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.schemas.dashboard_explanation import ExplanationEvent, Metric, Relation
from app.services.interpretation import SUMMARY_FIELDS, civil_summary_candidates, google_summary_key
from app.services.providers import AppleStepExclusion, excluded_daily_rows
from app.services.readers import (
    DailyInputBudget,
    DailyInputLimit,
    DashboardWindow,
    InputEvidence,
    daily_window,
    raw_interval_window,
    step_window_parts,
)

from .explanation_families import (
    ProjectionWitness,
    is_daily_projection,
    projection_links,
    version_rows,
)
from .explanation_metadata import WITNESS_RESERVATION, CellKey, Metadata

GOOGLE_TYPES: dict[str, Metric] = {
    "steps": "steps",
    "sleep": "sleep_seconds",
    "daily-resting-heart-rate": "resting_bpm",
    "daily-heart-rate-variability": "hrv_ms",
    "daily-oxygen-saturation": "spo2",
}


@dataclass(frozen=True)
class RawWitness:
    archive: str
    identifier: UUID | int
    digest: str

    @classmethod
    def from_id(cls, witness: str) -> "RawWitness | None":
        match = fullmatch(r"raw\.(google|garmin|apple)\.([a-z0-9-]+)\.([0-9a-f]{64})", witness)
        if match is None:
            return None
        archive, identifier, digest = match.groups()
        try:
            native = UUID(identifier) if archive == "google" else int(identifier)
        except ValueError:
            return None
        return cls(archive, native, digest)


@dataclass(frozen=True)
class Witnesses:
    members: Mapping[RawWitness, list[CellKey]]
    projections: Mapping[ProjectionWitness, list[CellKey]]
    unlinked: frozenset[CellKey]
    refused: bool = False

    def for_archive(self, archive: str) -> dict[UUID | int, RawWitness]:
        return {key.identifier: key for key in self.members if key.archive == archive}

    def refuse_corrections(self, meta: Metadata, anchors: Mapping[UUID | int, RawWitness]) -> None:
        meta.refused.update(
            ("corrections", cell) for anchor in anchors.values() for cell in self.members[anchor]
        )


def _witness_input(
    identifier: str, member: RawWitness | None, projection: ProjectionWitness | None
) -> tuple[str, object]:
    tables = {
        "google": RawHealthData.__tablename__,
        "apple": AppleRawRecord.__tablename__,
        "garmin": GarminRawRecord.__tablename__,
    }
    if member is not None:
        key = member.identifier if member.archive == "google" else str(member.identifier)
        return tables[member.archive], key
    if projection is not None:
        return tables[projection.provider.lower()], projection.identifier.hex
    return "unlinked_witness", identifier


def raw_witnesses(inputs: Mapping[CellKey, InputEvidence], budget: DailyInputBudget) -> Witnesses:
    members: dict[RawWitness, list[CellKey]] = defaultdict(list)
    projections: dict[ProjectionWitness, list[CellKey]] = defaultdict(list)
    unlinked = set()
    trial = DailyInputBudget(budget.max_rows, budget.max_bytes, budget)
    try:
        for cell, evidence in inputs.items():
            for identifier in evidence.ids:
                raw = RawWitness.from_id(identifier)
                projection = _projection(identifier, cell[1]) if raw is None else None
                table, native = _witness_input(identifier, raw, projection)
                trial.add(table, (native,), len(identifier.encode()), scope=WITNESS_RESERVATION)
                if raw is not None:
                    if not members[raw] or members[raw][-1] != cell:
                        members[raw].append(cell)
                    continue
                unlinked.add(cell)
                if projection is not None and (
                    not projections[projection] or projections[projection][-1] != cell
                ):
                    projections[projection].append(cell)
    except DailyInputLimit:
        return Witnesses({}, {}, frozenset(inputs), refused=True)
    trial.commit()
    return Witnesses(members, projections, frozenset(unlinked))


def _projection(identifier: str, metric: Metric) -> ProjectionWitness | None:
    match = fullmatch(
        r"projection\.(apple|garmin)\.([a-z0-9_-]+)\.([a-f0-9-]+)\.[a-f0-9]{64}", identifier
    )
    if match is None:
        return None
    archive, kind, native = match.groups()
    provider = archive.upper()
    if not is_daily_projection(provider, metric, kind):
        return None
    try:
        return ProjectionWitness(provider, metric, UUID(native))
    except ValueError:
        return None


@dataclass(frozen=True)
class HistoryWindow:
    window: DashboardWindow
    zone: ZoneInfo

    def days(
        self,
        kind: str,
        left: datetime | None,
        right: datetime | None,
        *,
        civil_day: str | None = None,
    ) -> tuple[date, ...]:
        if kind in SUMMARY_FIELDS:
            if civil_day is None:
                return ()
            day = date.fromisoformat(civil_day)
            return (day,) if self.window.first <= day < self.window.following else ()
        metric = GOOGLE_TYPES.get(kind)
        left, right = as_utc(left), as_utc(right)
        if metric is None:
            return ()
        if metric == "steps" and left is not None and right is not None and left < right:
            return tuple(
                day
                for ordinal in range(
                    self.window.first.toordinal(), self.window.following.toordinal()
                )
                if _step_intersects(day := date.fromordinal(ordinal), self.zone, left, right)
            )
        if metric == "sleep_seconds" and right is not None:
            if not self.window.start <= right < self.window.stop:
                return ()
            day = right.astimezone(self.zone).date()
        else:
            return ()
        return (day,) if self.window.first <= day < self.window.following else ()


def _step_intersects(day: date, zone: ZoneInfo, left: datetime, right: datetime) -> bool:
    window = daily_window(day, 1, zone)
    return left < window.stop and right > window.start


def event_time(at: datetime | None) -> str | None:
    utc = as_utc(at)
    return instant_text(utc) if utc is not None else None


@dataclass(frozen=True)
class VersionTransition:
    previous: str
    following: str
    at: datetime | None
    ordinal: int | None

    def fact(
        self, provider: str, source: str | None, relation: Relation
    ) -> ExplanationEvent | None:
        if not (HEX64.fullmatch(self.previous) and HEX64.fullmatch(self.following)):
            return None
        return ExplanationEvent(
            kind="correction",
            relation=relation,
            provider=provider,
            source=source,
            at=event_time(self.at),
            version=self.ordinal,
            from_hash=self.previous,
            to_hash=self.following,
            session_key=None,
            interval=None,
        )


async def google_versions(
    session: AsyncSession,
    meta: Metadata,
    witnesses: Witnesses,
    scope: HistoryWindow,
    sources: Mapping[CellKey, str | None],
) -> None:
    anchors = witnesses.for_archive("google")
    if not anchors:
        return
    old, current = RawHealthDataVersion, RawHealthData
    later = func.lead(old.payload_hash).over(partition_by=old.raw_id, order_by=old.version)
    next_ordinal = func.lead(old.version).over(partition_by=old.raw_id, order_by=old.version)
    kinds = tuple(SUMMARY_FIELDS)
    old_day = google_summary_key(session, old, kinds)
    current_day = google_summary_key(session, current, kinds)
    next_day = func.lead(old_day).over(partition_by=old.raw_id, order_by=old.version)
    later_start = func.lead(old.source_start_time).over(
        partition_by=old.raw_id, order_by=old.version
    )
    later_end = func.lead(old.source_end_time).over(partition_by=old.raw_id, order_by=old.version)
    query = (
        select(
            old.id,
            old.raw_id,
            old.data_type,
            old.version,
            old.payload_hash,
            func.coalesce(later, current.payload_hash),
            old.superseded_at,
            old.source_start_time,
            old.source_end_time,
            case((next_ordinal.is_(None), current.source_start_time), else_=later_start),
            case((next_ordinal.is_(None), current.source_end_time), else_=later_end),
            current.payload_hash,
            old_day,
            case((next_ordinal.is_(None), current_day), else_=next_day),
        )
        .join(current, current.id == old.raw_id)
        .where(database(session).among(old.raw_id, tuple(anchors)))
        .order_by(old.raw_id, old.version)
    )
    rows = await meta.read(session, query, old.__tablename__)
    if rows is None:
        witnesses.refuse_corrections(meta, anchors)
        return
    for (
        identifier,
        raw_id,
        kind,
        ordinal,
        previous,
        following,
        at,
        left,
        right,
        next_left,
        next_right,
        digest,
        old_day_key,
        next_day_key,
    ) in rows:
        witness = anchors[raw_id]
        if witness.digest != digest:
            continue
        days = set(scope.days(kind, left, right, civil_day=old_day_key))
        days.update(scope.days(kind, next_left, next_right, civil_day=next_day_key))
        partial = (
            old_day_key is None or next_day_key is None
            if kind in SUMMARY_FIELDS
            else None in (left, next_left, right, next_right)
        )
        for cell in witnesses.members[witness]:
            if partial:
                meta.partial_corrections.add(cell)
            if cell[0] in days and cell[1] == GOOGLE_TYPES.get(kind):
                fact = VersionTransition(previous, following, at, ordinal).fact(
                    GOOGLE,
                    sources[cell],
                    "contributor" if following == digest else "related_record",
                )
                if fact is not None:
                    meta.add(cell, fact, f"{identifier:020}")


async def google_supersessions(
    session: AsyncSession,
    meta: Metadata,
    witnesses: Witnesses,
    scope: HistoryWindow,
    sources: Mapping[CellKey, str | None],
) -> None:
    anchors = witnesses.for_archive("google")
    if not anchors:
        return
    link = RawHealthDataSupersession
    previous, holder = aliased(RawHealthData), aliased(RawHealthData)
    query = (
        select(
            cast(link.old_raw_id, String) + ":" + cast(link.new_raw_id, String),
            link.old_raw_id,
            link.new_raw_id,
            link.data_type,
            link.created_at,
            previous.source_start_time,
            previous.source_end_time,
            google_summary_key(session, previous, tuple(SUMMARY_FIELDS)),
        )
        .join(previous, previous.id == link.old_raw_id)
        .join(holder, holder.id == link.new_raw_id)
        .where(
            database(session).among(link.new_raw_id, tuple(anchors)),
            in_force(link),
            holder.source_deleted_at.is_(None),
            holder.is_quarantined.is_(False),
        )
        .order_by(link.old_raw_id, link.new_raw_id)
    )
    rows = await meta.read(session, query, link.__tablename__)
    if rows is None:
        witnesses.refuse_corrections(meta, anchors)
        return
    for _, old_id, holder_id, kind, at, left, right, civil_day in rows:
        days = scope.days(kind, left, right, civil_day=civil_day)
        for cell in witnesses.members[anchors[holder_id]]:
            if cell[0] in days and cell[1] == GOOGLE_TYPES.get(kind):
                meta.add(
                    cell,
                    ExplanationEvent(
                        kind="superseded",
                        relation="related_record",
                        provider=GOOGLE,
                        source=sources[cell],
                        at=event_time(at),
                        version=None,
                        from_hash=None,
                        to_hash=None,
                        session_key=None,
                        interval=None,
                    ),
                    str(old_id),
                )


async def google_quarantine(session: AsyncSession, meta: Metadata, scope: HistoryWindow) -> None:
    raw = RawHealthData
    window = scope.window
    summaries = tuple(kind for kind in GOOGLE_TYPES if kind not in ("steps", "sleep"))
    candidates = civil_summary_candidates(session, window.first, window.following, summaries)
    columns = (
        raw.id,
        raw.data_type,
        raw.source_start_time,
        raw.source_end_time,
        raw.is_quarantined,
    )

    # The normalized point key is unique. The Google member required for each
    # interval is also the only row that can supply its normalized flag.
    def intervals(model: type[Steps] | type[SleepSession], kind: str):
        return (
            select(*columns, model.is_quarantined.label("normalized"), null().label("civil_day"))
            .join(model, model.google_data_point_id == raw.google_data_point_id)
            .where(
                raw.data_type == kind,
                raw.source_deleted_at.is_(None),
                model.provider == GOOGLE,
                or_(raw.is_quarantined, model.is_quarantined),
            )
        )

    steps = intervals(Steps, "steps")
    parts = step_window_parts(session, raw, window.start, window.stop)
    sleep = intervals(SleepSession, "sleep").where(
        *raw_interval_window("sleep", raw, window.start, window.stop)
    )
    normalized = or_(*normalized_quarantined(raw, summaries))
    daily = (
        select(*columns, normalized, candidates.c.civil_day)
        .join(candidates, raw.id == candidates.c.id)
        .where(
            raw.data_type.in_(summaries),
            raw.source_deleted_at.is_(None),
            or_(raw.is_quarantined, normalized),
            candidates.c.civil_day >= window.first.isoformat(),
            candidates.c.civil_day < window.following.isoformat(),
        )
    )
    excluded = union_all(*(steps.where(*part) for part in parts), sleep, daily).subquery()
    query = select(excluded).order_by(excluded.c.id)
    rows = await meta.read(session, query, raw.__tablename__)
    if rows is None:
        meta.refused.update(
            ("quarantine", (date.fromordinal(ordinal), metric))
            for ordinal in range(window.first.toordinal(), window.following.toordinal())
            for metric in GOOGLE_TYPES.values()
        )
        return
    for identifier, kind, left, right, raw_flag, normalized_flag, civil_day in rows:
        event = ExplanationEvent(
            kind="quarantine_both"
            if raw_flag and normalized_flag
            else "quarantine_raw"
            if raw_flag
            else "quarantine_normalized",
            relation="excluded_candidate",
            provider=GOOGLE,
            source=None,
            at=None,
            version=None,
            from_hash=None,
            to_hash=None,
            session_key=None,
            interval=None,
        )
        for day in scope.days(kind, left, right, civil_day=civil_day):
            meta.add((day, GOOGLE_TYPES[kind]), event, str(identifier))


async def direct_quarantine(
    session: AsyncSession, meta: Metadata, scope: HistoryWindow, archives: frozenset[str]
) -> None:
    query = excluded_daily_rows(scope.window, archives)
    if query is None:
        return
    rows = await meta.read(session, query, "direct_quarantine", identity_columns=3)
    if rows is None:
        meta.refused.update(
            ("quarantine", (date.fromordinal(ordinal), metric))
            for ordinal in range(scope.window.first.toordinal(), scope.window.following.toordinal())
            for metric in GOOGLE_TYPES.values()
        )
        return
    for (
        identifier,
        provider,
        metric,
        left,
        right,
        civil_day,
        daily,
        offset,
        zone,
        alternate,
        raw,
    ) in rows:
        days = _direct_days(
            scope,
            provider,
            metric,
            civil_day,
            AppleStepExclusion(left, right, daily, offset, zone, alternate, raw),
        )
        source = HEALTH_KIT if provider == APPLE else provider
        event = ExplanationEvent(
            kind="quarantine_normalized",
            relation="excluded_candidate",
            provider=provider,
            source=source,
            at=None,
            version=None,
            from_hash=None,
            to_hash=None,
            session_key=None,
            interval=None,
        )
        for day in days:
            if scope.window.first <= day < scope.window.following:
                meta.add((day, metric), event, str(identifier))


def _direct_days(
    scope: HistoryWindow,
    provider: str,
    metric: Metric,
    civil_day: str | None,
    candidate: AppleStepExclusion,
) -> tuple[date, ...]:
    if civil_day is not None:
        try:
            return (date.fromisoformat(civil_day),)
        except ValueError:
            return ()
    if provider == APPLE and metric == "steps":
        bounds = candidate.bounds()
        if isinstance(bounds, date):
            return (bounds,)
        left, right = bounds
        if left == right:
            return (left.astimezone(scope.zone).date(),)
        return scope.days("steps", left, right)
    end = as_utc(candidate.end)
    return (end.astimezone(scope.zone).date(),)


@dataclass(frozen=True)
class DirectVersion:
    identifier: int
    digest: str
    first_seen: datetime


async def direct_versions(
    session: AsyncSession,
    meta: Metadata,
    witnesses: Witnesses,
    provider: str,
    sources: Mapping[CellKey, str | None],
) -> None:
    anchors = witnesses.for_archive(provider.lower())
    links = projection_links(session, provider, witnesses.projections)
    if not anchors and links is None:
        return
    model = AppleRawRecord if provider == APPLE else GarminRawRecord
    query = version_rows(session, model, anchors, links)
    rows = await meta.read(session, query, model.__tablename__)
    if rows is None:
        witnesses.refuse_corrections(meta, anchors)
        meta.refused.update(
            ("corrections", cell)
            for projection, cells in witnesses.projections.items()
            if projection.provider == provider
            for cell in cells
        )
        return
    families: dict[tuple[str, ...], list[DirectVersion]] = defaultdict(list)
    projected: dict[tuple[str, ...], set[CellKey]] = defaultdict(set)
    for _, digest, first_seen, projection, metric, identifier, *parts in rows:
        family_key = tuple(parts)
        if projection is not None:
            projected[family_key].update(
                witnesses.projections[ProjectionWitness(provider, metric, projection)]
            )
        elif identifier is not None:
            families[family_key].append(DirectVersion(identifier, digest, first_seen))
    for family_key, versions in families.items():
        evidence = FamilySelection(provider, sources, projected[family_key])
        _direct_transitions(meta, witnesses, anchors, versions, evidence)


@dataclass(frozen=True)
class FamilySelection:
    provider: str
    sources: Mapping[CellKey, str | None]
    projected: set[CellKey]


def _direct_transitions(
    meta: Metadata,
    witnesses: Witnesses,
    anchors: dict[UUID | int, RawWitness],
    versions: list[DirectVersion],
    evidence: FamilySelection,
) -> None:
    anchored: dict[CellKey, set[int]] = defaultdict(set)
    for version in versions:
        anchor = anchors.get(version.identifier)
        if anchor is not None and anchor.digest == version.digest:
            for cell in witnesses.members[anchor]:
                anchored[cell].add(version.identifier)
    for cell in evidence.projected:
        anchored.setdefault(cell, set())
    for ordinal, (old, new) in enumerate(zip(versions, versions[1:], strict=False), 1):
        for cell, selected in anchored.items():
            relation: Relation = (
                "contributor"
                if new.identifier in selected and cell not in evidence.projected
                else "related_record"
            )
            fact = VersionTransition(old.digest, new.digest, new.first_seen, ordinal).fact(
                evidence.provider,
                evidence.sources[cell],
                relation,
            )
            if fact is not None:
                meta.add(cell, fact, f"{old.identifier:020}")
