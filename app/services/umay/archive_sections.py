"""Track sections of one FIT file or FIT workout in the bounded protocol (read contract P12a).

A section read resolves its selector, the file's verified workout links and the track package in
one repeatable snapshot. The selector's raw rows become the anchor of the FIT channel's plan, so
the single membership predicate, ownership, revision and admission of list reads decide whether
they are listed. A file that is not listed, has no ready package, or whose span overlaps a
quarantined FIT-related row is answered with ``available: false`` and one reason, never with a
refusal that tells absent from withheld.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from re import fullmatch
from typing import Literal
from typing import cast as typed
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Integer,
    and_,
    cast,
    exists,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE, FIT_RECORD_PREFIX, MAX_FIT_BYTES
from app.core.normalization import canonical_json
from app.core.providers import FIT, GARMIN
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.garmin_tracks import GarminTrack, GarminTrackSession
from app.models.health import ExerciseSession, HeartRate
from app.models.identity_queries import plan_each_query
from app.models.raw_seen import last_seen
from app.models.state import RawHealthData as Raw
from app.services.interpretation import ARCHIVE_PROTOCOL, ArchiveQuery
from app.services.providers import (
    TRACK_METHOD,
    StoredTrack,
    TrackFormatError,
    section_rows,
    section_units,
    summary_fields,
)

from .archive_cursor import (
    PAGE_BYTES,
    ArchiveCipher,
    ArchiveRefusal,
    RecordOrder,
    SectionPosition,
    archive_evidence,
)
from .archive_rows import ArchiveAdapter, ArchivePlan, instant_text, utc_instant

_FILE_PREFIX = "garmin-fit:file:"
_LINKS = 16
_SECTIONS = ["track_summary", "samples", "laps", "events"]
_REPRESENTATIONS = {
    "track_summary": "track_summary",
    "samples": "track_samples",
    "laps": "track_laps",
    "events": "track_events",
}
# Which stored columns give a page's first and last instant.
_INSTANTS = {
    "samples": ("time", "time"),
    "laps": ("start_time", "time"),
    "events": ("time", "time"),
}
_BLOBS = {
    "track_summary": (),
    "samples": ("samples",),
    "laps": ("samples", "laps"),
    "events": ("events",),
}
type Reason = Literal[
    "anchor_not_listed", "no_verified_file_link", "track_not_ready", "withheld_quarantine_overlap"
]


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def section_fingerprint(query: ArchiveQuery) -> str:
    kind = "file_id" if query.file_id is not None else "workout_id"
    selector = query.file_id if query.file_id is not None else query.workout_id
    fields = [ARCHIVE_PROTOCOL, "records", "section", kind, selector, query.section]
    return _digest([*fields, query.timezone, query.provider])


@dataclass(frozen=True)
class _Member:
    """One listed anchor row with the facts its statement read; no body leaves SQL."""

    id: UUID
    data_type: str
    start: datetime | None
    payload_hash: str
    key: str
    named: bool
    name: object
    digest: object
    parser: object
    body_length: int | None
    padding: int | None
    seen: datetime | None
    ready: bool = False

    @property
    def order(self) -> RecordOrder:
        start = utc_instant(self.start)
        return RecordOrder(provider="fit", data_type=self.data_type, start=start, id=self.id)

    @property
    def signable(self) -> bool:
        """A stored version digest that a witness can name: 64 lowercase hex characters. Any
        other value makes the row unlisted for a section read, like an unknown one."""
        return isinstance(self.payload_hash, str) and (
            fullmatch("[0-9a-f]{64}", self.payload_hash) is not None
        )

    def witness(self, signer: ArchiveEvidence) -> str | None:
        """The evidence ID a listing sends for this row: protected for a file, a workout and
        any record that names a device; None when the stored digest cannot be signed."""
        if not self.signable:
            return None
        if self.data_type in (FIT_FILE.name, FIT_EXERCISE.name) or self.named:
            return signer.version("fit", "raw", self.id, self.payload_hash)
        return f"raw.google.{self.id}.{self.payload_hash}"

    @property
    def content(self) -> str | None:
        """The file's content digest when its stored facts are consistent, else None."""
        if (
            self.data_type != FIT_FILE.name
            or not self.signable
            or self.start is not None
            or not isinstance(self.digest, str)
            or fullmatch("[0-9a-f]{64}", self.digest) is None
            or self.name != _FILE_PREFIX + self.digest
            or self.key != self.name
            or type(self.parser) is not int
        ):
            return None
        return self.digest

    @property
    def byte_size(self) -> int:
        length, padding = self.body_length, self.padding
        if (
            length is None
            or padding is None
            or length % 4
            or length > (MAX_FIT_BYTES + 2) // 3 * 4
            or not 0 <= padding <= 2
            or length // 4 * 3 - padding > MAX_FIT_BYTES
        ):
            raise ArchiveRefusal("archive_record_unavailable")
        return length // 4 * 3 - padding


@dataclass(frozen=True)
class _Package:
    intact: bool
    status: str
    method: int
    sample_count: int
    summary: dict
    blobs: dict[str, bytes]

    @property
    def ready(self) -> bool:
        return self.status == "ready" and self.method == TRACK_METHOD and self.sample_count > 0

    def stored(self) -> StoredTrack:
        empty = b""
        return StoredTrack(
            self.blobs.get("samples", empty),
            self.blobs.get("laps", empty),
            self.blobs.get("events", empty),
            self.summary,
            self.sample_count,
        )

    def origin(self) -> datetime:
        """The stored start as a UTC instant; a start whose UTC instant leaves the calendar is
        refused here, before anything is written."""
        try:
            moment = datetime.fromisoformat(self.summary["start_time"])
            elapsed = self.summary["elapsed_seconds"]
            if moment.tzinfo is None or type(elapsed) not in (int, float) or elapsed < 0:
                raise ValueError
            return moment.astimezone(UTC)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ArchiveRefusal("archive_record_unavailable") from None

    def span(self) -> tuple[datetime, datetime]:
        """Both ends in UTC, checked inside the guard: a finite elapsed time can still name no
        instant (1e308 seconds, or an end past the calendar)."""
        start = self.origin()
        try:
            return start, (start + timedelta(seconds=self.summary["elapsed_seconds"]))
        except OverflowError:
            raise ArchiveRefusal("archive_record_unavailable") from None

    def limits(self) -> tuple[float, float]:
        """The time offsets that name a representable instant from the origin, a day short of
        the calendar's ends so that no offset in range overflows when it is added."""
        origin = self.origin()
        low = datetime(1, 1, 2, tzinfo=UTC) - origin
        high = datetime(9999, 12, 30, tzinfo=UTC) - origin
        return low.total_seconds(), high.total_seconds()


@dataclass(frozen=True)
class _Resolved:
    file: _Member | None = None
    workout: _Member | None = None
    workouts: tuple[_Member, ...] = ()
    reason: Reason | None = None


@dataclass(frozen=True)
class _Read:
    query: ArchiveQuery
    signer: ArchiveEvidence
    cipher: ArchiveCipher
    fingerprint: str
    position: SectionPosition | None


async def read_section(sessions: SessionFactory, query: ArchiveQuery, settings: Settings) -> dict:
    """One page of one section; the caller turns ``ArchiveRefusal`` into its wire code."""
    try:
        cipher = ArchiveCipher.from_settings(settings)
    except Exception:
        code = "invalid_cursor" if query.cursor is not None else "archive_record_unavailable"
        raise ArchiveRefusal(code) from None
    position = cipher.open(query.cursor) if query.cursor else None
    fingerprint = section_fingerprint(query)
    if position is not None and (
        not isinstance(position, SectionPosition) or position.query != fingerprint
    ):
        raise ArchiveRefusal("cursor_query_mismatch")
    read = _Read(query, archive_evidence(settings), cipher, fingerprint, position)
    identifier = UUID((query.file_id or query.workout_id or "").split(".")[-2])
    fit_query = query.model_copy(update={"provider": "fit"})
    async with (
        sessions() as session,
        database(session).readonly(session, repeatable=True),
        database(session).private_sql(session),
    ):
        await plan_each_query(session)
        links, crowded, unresolved = await _links(session, query, identifier)
        anchor = frozenset({identifier, *links, *(i for found in links.values() for i in found)})
        plan = ArchivePlan.for_anchor(fit_query, anchor)
        plan = await plan.with_ownership(session)
        inputs = await plan.revision(session)
        members = await _members(session, plan)
        resolved = _resolve(read, members, links)
        if crowded and resolved.reason != "anchor_not_listed":
            # Only after the tag and membership checks: a forged, hidden or unknown selector
            # answers like any other unlisted one.
            raise ArchiveRefusal("archive_record_unavailable")
        package = None
        if resolved.reason is None and resolved.file is not None:
            package = await _package(session, resolved.file, query.section or "")
            if package is None or not package.ready:
                resolved = replace(resolved, reason="track_not_ready")
            elif resolved.file.id in unresolved or await _withheld(
                session, package.span(), links.get(resolved.file.id)
            ):
                # A durable link that no longer reaches its workout leaves that workout's
                # quarantine unknown: withhold, as for a known quarantine.
                resolved = replace(resolved, reason="withheld_quarantine_overlap")
        revision = _revision(inputs, resolved, package)
        if position is not None and position.revision != revision:
            raise ArchiveRefusal("stale_cursor")
        scope = plan.scope()
        if len(_wire(scope)) > 2048:
            raise ArchiveRefusal("response_budget_exceeded")
        page = _envelope(query, scope)
        if resolved.reason is not None or resolved.file is None or package is None:
            return _unavailable(page, query, resolved.reason or "anchor_not_listed")
        return _section_page(read, page, resolved, package, revision)


type _Links = dict[UUID, frozenset[UUID]]


async def _links(
    session: AsyncSession, query: ArchiveQuery, identifier: UUID
) -> tuple[_Links, bool, frozenset[UUID]]:
    """The selector's verified file links in one statement: files, then their FIT workouts,
    whether there were more than a read serves (decided after the anchor is checked), and the
    files with a durable workout link (``garmin_track_sessions``) that reaches no FIT workout
    record through a current FIT session.

    A workout reaches a file only through its normalized FIT session, the upload's
    ``garmin_track_sessions`` link and the content-addressed file row; never by time."""
    link, other = GarminTrackSession, aliased(GarminTrackSession)
    raw_file, workout, sibling = aliased(Raw), aliased(Raw), aliased(Raw)
    first, second = aliased(ExerciseSession), aliased(ExerciseSession)
    if query.file_id is not None:
        files = select(raw_file.id.label("file_id"), raw_file.google_data_point_id.label("key"))
        files = files.where(raw_file.id == identifier, raw_file.data_type == FIT_FILE.name)
    else:
        files = (
            select(raw_file.id.label("file_id"), raw_file.google_data_point_id.label("key"))
            .select_from(workout)
            .join(first, _fit_session(first, workout.google_data_point_id))
            .join(link, link.source_record_id == first.source_record_id)
            .join(
                raw_file,
                and_(
                    raw_file.google_data_point_id == _FILE_PREFIX + link.source_sha256,
                    raw_file.data_type == FIT_FILE.name,
                ),
            )
            .where(workout.id == identifier, workout.data_type == FIT_EXERCISE.name)
            .distinct()
            .limit(_LINKS + 1)
        )
    seed = files.cte("p12_file_links")
    pairs = (
        select(seed.c.file_id, sibling.id, other.source_record_id)
        .select_from(seed)
        .outerjoin(other, other.source_sha256 == func.substr(seed.c.key, len(_FILE_PREFIX) + 1))
        .outerjoin(second, _fit_session(second, None, other.source_record_id))
        .outerjoin(
            sibling,
            and_(
                sibling.google_data_point_id == second.google_data_point_id,
                sibling.data_type == FIT_EXERCISE.name,
            ),
        )
        .distinct()
        .limit((_LINKS + 1) ** 2)
    )
    rows = (await session.execute(pairs)).all()
    links: dict[UUID, set[UUID]] = {}
    unresolved: set[UUID] = set()
    for file, exercise, durable in rows:
        links.setdefault(file, set()).update(() if exercise is None else (exercise,))
        if durable is not None and exercise is None:
            unresolved.add(file)
    exercises = set().union(*links.values())
    crowded = len(rows) > _LINKS**2 or len(links) > _LINKS or len(exercises) > _LINKS
    found = {file: frozenset(members) for file, members in links.items()}
    return found, crowded, frozenset(unresolved)


def _fit_session(
    row: type[ExerciseSession],
    key: ColumnElement | InstrumentedAttribute | None,
    source: InstrumentedAttribute | None = None,
):
    conditions: list[ColumnElement[bool]] = [row.provider.in_((FIT, GARMIN))]
    if key is not None:
        conditions.append(row.google_data_point_id == key)
        conditions.append(func.substr(row.source_record_id, 1, len(FIT_RECORD_PREFIX)) == "fit:")
    if source is not None:
        conditions.append(row.source_record_id == source)
    return and_(*conditions)


async def _members(session: AsyncSession, plan: ArchivePlan) -> dict[UUID, _Member]:
    """Every listed anchor row and its facts in one statement; bodies stay in SQL."""
    db = database(session)
    (adapter,) = plan.adapters
    if not isinstance(adapter, ArchiveAdapter):
        raise ArchiveRefusal("archive_record_unavailable")
    raw_json: ColumnElement = Raw.__table__.c.raw_json
    body = db.archive_fit_body_text(raw_json)
    scalar = db.archive_scalar
    statement = select(
        Raw.id,
        Raw.data_type,
        Raw.source_start_time,
        Raw.payload_hash,
        Raw.google_data_point_id,
        db.archive_fit_device_name(Raw.raw_json).is_not(None),
        scalar(raw_json, ("name",)),
        scalar(raw_json, (FIT_FILE.json_key, "sha256")),
        scalar(raw_json, (FIT_FILE.json_key, "parserVersion")),
        cast(func.length(body), Integer),
        cast(func.length(body) - func.length(func.rtrim(body, "=")), Integer),
        last_seen(Raw),
        _ready_package(Raw.google_data_point_id),
    ).where(*adapter.filters(session, plan.query))
    members = {}
    for row in (await session.execute(statement)).all():
        identifier, kind, start, version, key, named, name, digest, parser, *rest = row
        length, padding = (typed(int | None, value) for value in rest[:2])
        seen, ready = typed(datetime | None, rest[2]), bool(rest[3])
        facts = []
        for value in (name, digest, parser):
            try:
                facts.append(_json(value))
            except ValueError:
                facts.append(None)
        name, digest, parser = facts
        members[identifier] = _Member(
            identifier,
            kind,
            start,
            version,
            key,
            bool(named),
            name,
            digest,
            parser,
            length,
            padding,
            seen,
            bool(ready),
        )
    return members


def _ready_package(key: InstrumentedAttribute[str]) -> ColumnElement[bool]:
    """Whether a file row's content has a ready package of the current method (the dashboard's
    rule, garmin_track_sources._ready); false for every other row."""
    return (
        select(GarminTrack.source_sha256)
        .where(
            GarminTrack.source_sha256 == func.substr(key, len(_FILE_PREFIX) + 1),
            GarminTrack.method_version == TRACK_METHOD,
            GarminTrack.status == "ready",
            GarminTrack.sample_count > 0,
        )
        .exists()
    )


def _json(value: object) -> object:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError
    return json.loads(value)


def _resolve(read: _Read, members: dict[UUID, _Member], links: _Links) -> _Resolved:
    query, signer = read.query, read.signer
    selector = query.file_id or query.workout_id or ""
    anchor = members.get(UUID(selector.split(".")[-2]))
    if query.file_id is not None:
        if anchor is None or anchor.content is None:
            return _Resolved(reason="anchor_not_listed")
        tag = signer.version("fit", "file", anchor.id, anchor.content)
        if not hmac.compare_digest(tag, selector):
            return _Resolved(reason="anchor_not_listed")
        return _Resolved(file=anchor, workouts=_workouts(members, links.get(anchor.id)))
    if (
        anchor is None
        or anchor.data_type != FIT_EXERCISE.name
        or anchor.start is None
        or (witness := anchor.witness(signer)) is None
        or not hmac.compare_digest(witness, selector)
    ):
        return _Resolved(reason="anchor_not_listed")
    linked = [members[i] for i in links if i in members and members[i].content is not None]
    if not linked:
        return _Resolved(workout=anchor, reason="no_verified_file_link")
    # The newest listed upload with a ready package wins, as for the dashboard track (last
    # sighting, then digest); without one the workout has no track yet.
    ready = [member for member in linked if member.ready]
    if not ready:
        return _Resolved(workout=anchor, reason="track_not_ready")
    newest = max(ready, key=lambda member: (member.seen, member.content))
    workouts = _workouts(members, links.get(newest.id))
    return _Resolved(file=newest, workout=anchor, workouts=workouts)


def _workouts(members: dict[UUID, _Member], linked: frozenset[UUID] | None) -> tuple[_Member, ...]:
    """The selected file's listed FIT workouts that have a usable witness."""
    listed = (members[i] for i in linked or () if i in members)
    return tuple(
        m for m in listed if m.data_type == FIT_EXERCISE.name and m.start is not None and m.signable
    )


async def _package(session: AsyncSession, file: _Member, section: str) -> _Package | None:
    """The selected file's integrity bit and the current method's package of it (summary,
    counts and only the blobs the section reads), in one statement read from the admitted
    file row with the package outer-joined: a body that is not intact refuses the read whether
    or not a package exists; None when the file has no package."""
    blobs = _BLOBS[section]
    db = database(session)
    package = (
        select(
            GarminTrack.status,
            GarminTrack.method_version,
            GarminTrack.sample_count,
            GarminTrack.summary,
            *(getattr(GarminTrack, name) for name in blobs),
        )
        .where(
            GarminTrack.source_sha256 == file.content, GarminTrack.method_version == TRACK_METHOD
        )
        .subquery("p12_package")
    )
    raw = Raw.__table__
    # Only the selected, admitted file is hashed, and only the comparison bit comes back.
    intact = db.archive_fit_body_digest(raw.c.raw_json) == file.content
    statement = (
        select(intact.label("intact"), *package.c)
        .select_from(raw.outerjoin(package, true()))
        .where(raw.c.id == file.id)
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        raise ArchiveRefusal("archive_record_unavailable")
    bit, status, method, count, summary, *stored = typed(tuple[object, ...], tuple(row))
    if bit is not True:
        # Not a JSON string of strict base64 within the size limit, or not the stored digest.
        raise ArchiveRefusal("archive_record_unavailable")
    if status is None:
        return None
    if not isinstance(summary, dict):
        raise ArchiveRefusal("archive_record_unavailable")
    blob_map = typed(dict[str, bytes], dict(zip(blobs, stored, strict=True)))
    return _Package(
        True, typed(str, status), typed(int, method), typed(int, count), summary, blob_map
    )


async def _withheld(
    session: AsyncSession, span: tuple[datetime, datetime], linked: frozenset[UUID] | None
) -> bool:
    """Withhold, never attach: any quarantined FIT-related row inside the file's span, or any
    quarantined workout of the file (its raw record or its normalized session), whatever its
    time.

    A package has no per-sample identity, so a quarantined heart-rate cell could come back
    through the samples' heart_rate column. Over-approximates on purpose. The workout check is
    on the quarantine flags, not on listing: a corrected workout is linked but not listed."""
    start, end = span
    db = database(session)
    fit_raw = (FIT_EXERCISE.name, FIT_HEART_RATE.name)
    fit_types = (FIT_FILE.name, *fit_raw)

    def fit_related(model: type[ExerciseSession] | type[HeartRate]):
        key = select(Raw.id).where(
            Raw.google_data_point_id == model.google_data_point_id, Raw.data_type.in_(fit_types)
        )
        return or_(
            model.provider.in_((FIT, GARMIN)),
            func.substr(model.source_record_id, 1, len(FIT_RECORD_PREFIX)) == FIT_RECORD_PREFIX,
            key.exists(),
        )

    raws = select(Raw.id).where(
        Raw.data_type.in_(fit_raw),
        Raw.is_quarantined.is_(True),
        Raw.source_start_time <= end,
        func.coalesce(Raw.source_end_time, Raw.source_start_time) >= start,
    )
    exercises = select(ExerciseSession.id).where(
        ExerciseSession.is_quarantined.is_(True),
        ExerciseSession.start_time <= end,
        ExerciseSession.end_time >= start,
        fit_related(ExerciseSession),
    )
    hearts = select(HeartRate.id).where(
        HeartRate.is_quarantined.is_(True),
        HeartRate.timestamp >= start,
        HeartRate.timestamp <= end,
        fit_related(HeartRate),
    )
    workouts = sorted(linked or ())
    linked_raws = select(Raw.id).where(db.among(Raw.id, workouts), Raw.is_quarantined.is_(True))
    linked_keys = select(Raw.google_data_point_id).where(db.among(Raw.id, workouts))
    linked_sessions = select(ExerciseSession.id).where(
        ExerciseSession.is_quarantined.is_(True),
        ExerciseSession.google_data_point_id.in_(linked_keys),
    )
    found = or_(
        exists(raws),
        exists(exercises),
        exists(hearts),
        exists(linked_raws),
        exists(linked_sessions),
    )
    return bool(await session.scalar(select(found.label("p12_span_quarantine"))))


def _revision(inputs: str, resolved: _Resolved, package: _Package | None) -> str:
    # The time origin shifts every delivered instant, so a moved origin ends an open walk.
    stored = (
        [package.status, package.method, package.sample_count, package.summary.get("start_time")]
        if package is not None
        else None
    )
    file = resolved.file
    selected = [str(file.id), file.payload_hash, file.content] if file is not None else None
    return _digest(["archive-section", 1, inputs, selected, stored, resolved.reason])


def _envelope(query: ArchiveQuery, scope: dict) -> dict:
    return {
        "archive_protocol": ARCHIVE_PROTOCOL,
        "action": "records",
        "timezone": query.timezone,
        "provider": query.provider,
        "data_type": None,
        "provider_scope": scope,
        "next_offset": None,
        "next_cursor": None,
        "date_basis": None,
        "start_date": None,
        "end_date": None,
        "section": query.section,
        "file_id": query.file_id,
        "workout_id": query.workout_id,
        "available": True,
        "records": [],
    }


def _unavailable(page: dict, query: ArchiveQuery, reason: str) -> dict:
    routes = ["undated_fit_listing"]
    if query.workout_id is not None:
        routes = ["dated_fit_listing", *routes]
    return page | {"available": False, "reason": reason, "open_routes": routes}


def _section_page(
    read: _Read, page: dict, resolved: _Resolved, package: _Package, revision: str
) -> dict:
    file = resolved.file
    if file is None or file.content is None:
        raise ArchiveRefusal("archive_record_unavailable")
    item = {
        "provider": "fit",
        "data_type": FIT_FILE.name,
        "start": None,
        "end": None,
        "source_timezone": None,
        "payload": None,
        "evidence_id": _required(file.witness(read.signer)),
        "representation": _REPRESENTATIONS[read.query.section or ""],
    }
    if read.query.section == "track_summary":
        start, end = package.span()
        payload = {
            "method_version": package.method,
            "status": package.status,
            "sample_count": package.sample_count,
            "time_origin": instant_text(start),
            "summary": _checked_summary(package.summary),
            "file": {
                "file_id": read.signer.version("fit", "file", file.id, file.content),
                "byte_size": file.byte_size,
                "parser_version": file.parser,
            },
            "workouts": sorted(
                _required(workout.witness(read.signer)) for workout in resolved.workouts
            ),
            "sections": _SECTIONS,
            "withheld": [],
        }
        item |= {"start": instant_text(start), "end": instant_text(end), "payload": payload}
        return _checked(page | {"records": [item]})
    return _rows_page(read, page | {"records": [item]}, resolved, package, revision)


def _required(witness: str | None) -> str:
    # Unreachable for a resolved file or a listed workout: both were checked as signable.
    if witness is None:
        raise ArchiveRefusal("archive_record_unavailable")
    return witness


def _checked_summary(stored: dict) -> dict:
    try:
        return summary_fields(stored)
    except TrackFormatError:
        raise ArchiveRefusal("archive_record_unavailable") from None


def _checked(page: dict) -> dict:
    if len(_wire(page)) > PAGE_BYTES:
        raise ArchiveRefusal("response_budget_exceeded")
    return page


def _wire(page: dict) -> bytes:
    return json.dumps(page, ensure_ascii=False, allow_nan=False).encode()


def _rows_page(
    read: _Read, page: dict, resolved: _Resolved, package: _Package, revision: str
) -> dict:
    section = read.query.section
    if section not in ("samples", "laps", "events") or resolved.file is None:
        raise ArchiveRefusal("archive_record_unavailable")
    file = resolved.file
    position = read.position
    first = position.next_index if position is not None else 0
    try:
        rows = section_rows(package.stored(), section, first, package.limits())
    except TrackFormatError:
        raise ArchiveRefusal("archive_record_unavailable") from None
    template = SectionPosition(
        query=read.fingerprint,
        revision=revision,
        anchor=file.order,
        payload_hash=file.payload_hash,
        section=section,
        method_version=package.method,
        content_digest=rows.content_digest,
        next_index=max(1, rows.total_rows - 1),
        total_rows=max(2, rows.total_rows),
        workout=resolved.workout.order if resolved.workout is not None else None,
    )
    if position is not None:
        if position.content_digest != rows.content_digest:
            raise ArchiveRefusal("stale_cursor")
        expected = template.model_copy(
            update={"next_index": position.next_index, "total_rows": rows.total_rows}
        )
        if position != expected or first >= rows.total_rows:
            raise ArchiveRefusal("invalid_cursor")
    origin = package.origin()

    def build(count: int, cursor: str | None) -> dict:
        columns = {name: values[:count] for name, values in rows.columns.items()}
        following = first + count if first + count < rows.total_rows else None
        start_name, end_name = _INSTANTS[section]
        first_value = columns.get(start_name, [None])[:1] or [None]
        last_value = columns.get(end_name, [None])[-1:] or [None]
        (item,) = page["records"]
        payload = {
            "first_index": first,
            "row_count": count,
            "total_rows": rows.total_rows,
            "next_index": following,
            "time_origin": instant_text(origin),
            "time_unit": "s",
            "units": section_units(list(columns)),
            "columns": columns,
            "withheld_columns": [],
        }
        item = item | {
            "start": _instant(origin, first_value[0]),
            "end": _instant(origin, last_value[0]),
            "payload": payload,
        }
        return page | {"next_cursor": cursor if following is not None else None, "records": [item]}

    def cursor_for(count: int) -> SectionPosition | None:
        if first + count >= rows.total_rows:
            return None
        return template.model_copy(
            update={"next_index": first + count, "total_rows": rows.total_rows}
        )

    def size(count: int) -> int:
        following = cursor_for(count)
        placeholder = "x" * ArchiveCipher.sealed_length(following) if following else None
        return len(_wire(build(count, placeholder)))

    available = len(rows.widths)
    if not available:
        return _checked(build(0, None))
    base = size(0)
    count, used = 0, base
    for width in rows.widths:
        if used + width > PAGE_BYTES:
            break
        used += width
        count += 1
    count = max(1, count)
    while count > 1 and size(count) > PAGE_BYTES:
        count -= 1
    while count < available and size(count + 1) <= PAGE_BYTES:
        count += 1
    following = cursor_for(count)
    sealed = read.cipher.seal(following) if following is not None else None
    return _checked(build(count, sealed))


def _instant(origin: datetime, value: object) -> str | None:
    if type(value) not in (int, float):
        return None
    try:
        return instant_text(origin + timedelta(seconds=value))  # type: ignore[arg-type]
    except OverflowError:  # Unreachable: section_rows checks every offset against the limits.
        raise ArchiveRefusal("archive_record_unavailable") from None
