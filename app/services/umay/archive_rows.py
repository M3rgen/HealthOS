"""One current, eligible archive population for grouping, keyset reads and body admission."""

import hashlib
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Integer,
    Select,
    String,
    Table,
    Uuid,
    and_,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    text,
    true,
    union_all,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.selectable import CTE, FromClause

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import get_settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE, FIT_NORMALIZED, FIT_RECORD_PREFIX
from app.core.normalization import canonical_json
from app.core.provider_scope import Provider, Reason, part, provider_scope
from app.core.providers import APPLE, FIT, GARMIN, GARMIN_KEY_PREFIX, GOOGLE
from app.db.archive_ownership import (
    CELLS,
    DISPOSITIONS,
    ArchiveDiscovery,
    ArchiveFacts,
    ArchiveOwnershipIntegrity,
    archive_discovery_export,
    archive_ownership_valid,
    archive_revision_with_owners,
    discover_archive_facts,
    finish_archive_revision,
)
from app.db.archive_projection import archive_population_summary
from app.db.base import Base
from app.db.dialect import PostgreSQL, database
from app.models.apple import AppleRawRecord
from app.models.eligibility import NORMALIZED_TABLES
from app.models.garmin import GarminRawRecord
from app.models.identity_queries import in_force_sql
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataEvent, RawHealthDataVersion
from app.models.state import RawHealthData as Raw
from app.services.interpretation import ARCHIVE_PROTOCOL, ArchiveQuery
from app.services.providers import (
    ARCHIVE_METRIC_ALIASES,
    MANUAL_UNITS,
    MANUAL_WORKOUT,
    SAMPLE_SHAPES,
    ArchiveBindings,
    DirectChannel,
    LedgerCell,
    archive_direct_candidate_cells,
    archive_direct_models,
    demo_marks,
    direct_archive_body,
    direct_archive_metadata,
    manual_archive_members,
    plugin_archive_bindings,
    plugin_archive_body,
    plugin_archive_candidate_cells,
    plugin_archive_labels,
    plugin_archive_members,
    plugin_output_claim,
    recorded_heart_cell,
    resolve_direct_archive_cells,
    sample_archive_members,
)

from .archive_cursor import (
    ArchiveRefusal,
    Channel,
    InventoryPosition,
    Position,
    RecordOrder,
    RecordsPosition,
    StreamOrder,
    archive_evidence,
)

_FIT_TYPES = (FIT_FILE.name, FIT_EXERCISE.name, FIT_HEART_RATE.name)


def _projection_type(
    raw: type[Raw],
    model: str,
    types: tuple[str, ...],
    subtype: ColumnElement,
    provider: ColumnElement,
):
    if not types:
        # A start-only interval can use the scalar table under the parser's type.
        is_fit = raw.data_type.in_(tuple(FIT_NORMALIZED))
        return and_(
            subtype == case(FIT_NORMALIZED, value=raw.data_type, else_=raw.data_type),
            or_(
                and_(is_fit, provider.in_((FIT, GARMIN))),
                and_(~is_fit, provider == GOOGLE),
            ),
        )
    kind = raw.data_type.in_(types)
    if "metric_type" in Base.metadata.tables[model].c:
        return and_(kind, subtype == raw.data_type)
    # energy_expenditure stores neither the native subtype nor a link to the raw record.
    # A quarantined row blocks every candidate with the same source key.
    ambiguous_ownership = model == "energy_expenditure"
    if ambiguous_ownership:
        return kind
    fit_types = tuple(
        native for native, parser_type in FIT_NORMALIZED.items() if parser_type in types
    )
    if fit_types:
        return or_(
            and_(provider == GOOGLE, kind),
            and_(provider.in_((FIT, GARMIN)), raw.data_type.in_(fit_types)),
        )
    return kind


def _exact_prefix(column: ColumnElement[str], prefix: str):
    # Substring equality is case-sensitive on both engines; LIKE is not on the test engine.
    return func.substr(column, 1, len(prefix)) == prefix


def _direct_projection(table: Table):
    # Garmin API rows carry the Garmin namespace and a kind:key source ID.
    # Garmin FIT rows carry a fit: source ID, regardless of the raw key's spelling.
    return or_(
        table.c.provider == APPLE,
        and_(
            table.c.provider == GARMIN,
            _exact_prefix(table.c.google_data_point_id, GARMIN_KEY_PREFIX),
            table.c.source_record_id.is_not(None),
            ~_exact_prefix(table.c.source_record_id, FIT_RECORD_PREFIX),
        ),
    )


def _cross_channel_key(raw: type[Raw]):
    sibling = aliased(Raw)
    return (
        select(sibling.id)
        .where(
            sibling.google_data_point_id == raw.google_data_point_id,
            sibling.data_type.in_(_FIT_TYPES) != raw.data_type.in_(_FIT_TYPES),
        )
        .correlate(raw)
        .exists()
    )


def _intrinsically_live(raw: type[Raw]):
    return and_(raw.source_deleted_at.is_(None), raw.is_quarantined.is_(False))


def _archive_member(session: AsyncSession, ownership: FromClause | None):
    holder = aliased(Raw)
    link = RawHealthDataSupersession

    def available(raw: type[Raw]):
        intrinsic = _intrinsically_live(raw)
        if ownership is None:
            return intrinsic
        c = ownership.c
        claim = c.provider == "shared"
        denied = (
            select(c.raw_id)
            .where(claim, database(session).archive_uuid(case((claim, c.raw_id))) == raw.id)
            .correlate(raw)
            .exists()
        )
        return and_(intrinsic, ~denied)

    replacement = (
        select(link.new_raw_id)
        .join(holder, holder.id == link.new_raw_id)
        .where(link.old_raw_id == Raw.id, text(in_force_sql(link.__tablename__)), available(holder))
        .correlate(Raw)
        .exists()
    )
    return and_(available(Raw), ~replacement)


def _ownership_input(session: AsyncSession, facts: ArchiveFacts | FromClause | None):
    if isinstance(facts, ArchiveFacts):
        if not facts.count:
            return None
        return (
            database(session)
            .archive_fact_relation(facts.encoded, DISPOSITIONS)
            .cte("archive_bound_owners")
            .prefix_with("MATERIALIZED")
        )
    return facts


def utc_instant(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def instant_text(value: datetime | None) -> str | None:
    instant = utc_instant(value)
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z") if instant else None


@dataclass(frozen=True)
class ArchiveStream:
    order: StreamOrder
    count: int
    first: datetime | None
    last: datetime | None
    undated_count: int
    first_source_day: str | None
    last_source_day: str | None
    apple_unsafe: bool

    @classmethod
    def from_row(cls, row: RowMapping) -> "ArchiveStream":
        return cls(
            StreamOrder(provider=row["provider"], data_type=row["data_type"]),
            row["count"],
            row["first"],
            row["last"],
            row["undated_count"],
            row.get("first_source_day"),
            row.get("last_source_day"),
            bool(row.get("apple_unsafe")),
        )


@dataclass(frozen=True)
class ArchiveRecord:
    order: RecordOrder
    end: datetime | None
    source_timezone: str | None
    payload_hash: str
    projection_quarantined: bool = False
    apple_channel: str | None = None
    apple_kind: str | None = None
    plugin_id: str | None = None
    plugin_channel: str | None = None
    plugin_reference: str | None = None
    legacy_table: str | None = None

    @classmethod
    def from_row(cls, row: RowMapping) -> "ArchiveRecord":
        order = RecordOrder(
            provider=row["provider"],
            data_type=row["data_type"],
            id=row.get(
                "id",
                row.get("uuid_id") if row.get("uuid_id") is not None else row.get("integer_id"),
            ),
            start=utc_instant(row["source_start_time"]),
            plugin_store=row.get("plugin_store"),
            source_day=date.fromisoformat(row["source_day"]) if row.get("source_day") else None,
        )
        return cls(
            order,
            row["source_end_time"],
            row["source_timezone"],
            row["payload_hash"],
            row.get("projection_quarantined") or False,
            row.get("apple_channel"),
            row.get("apple_kind"),
            row.get("plugin_id"),
            row.get("plugin_channel"),
            row.get("plugin_reference"),
            row.get("legacy_table"),
        )


@dataclass(frozen=True)
class ArchiveAdapter:
    provider: Literal["google", "fit"]

    ownership: FromClause | None = None
    # A section read's raw rows. List reads never set it: their statements stay unchanged.
    anchor: frozenset[UUID] | None = None

    def accepts(self, native_type: str) -> bool:
        return (native_type in _FIT_TYPES) == (self.provider == "fit")

    def filters(self, session: AsyncSession, query: ArchiveQuery) -> tuple:
        return (
            _archive_member(session, self.ownership),
            *self.candidate_filters(session, query),
        )

    def candidate_filters(self, session: AsyncSession, query: ArchiveQuery) -> tuple:
        kind = query.data_type
        dialect = database(session)
        channel = Raw.data_type.in_(_FIT_TYPES)
        filters: list[ColumnElement[bool]] = [channel if self.provider == "fit" else ~channel]
        if self.anchor is not None:
            # The anchor replaces the date or undated predicate; the membership predicate,
            # ownership, revision and admission built on these filters apply unchanged.
            return (*filters, dialect.among(Raw.id, sorted(self.anchor)))
        if kind is not None:
            filters.append(dialect.archive_type(Raw.data_type, kind))
        if query.date_basis == "undated":
            filters.append(Raw.source_start_time.is_(None))
        elif query.action == "records":
            start, stop = query.archive_source_bounds()
            filters.extend(
                (
                    Raw.source_start_time < stop,
                    func.coalesce(Raw.source_end_time, Raw.source_start_time) >= start,
                )
            )
        return tuple(filters)

    def metadata(
        self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder | None = None
    ):
        filters = self.filters(session, query)
        if target is not None:
            filters = (*filters, Raw.id == target.id)
        return select(
            literal(self.provider).label("provider"),
            Raw.data_type,
            Raw.id,
            Raw.source_start_time,
            Raw.source_end_time,
            Raw.source_timezone,
            Raw.payload_hash,
        ).where(*filters)

    def revision(self, session: AsyncSession, query: ArchiveQuery):
        history = (
            select(func.max(RawHealthDataVersion.id))
            .where(RawHealthDataVersion.raw_id == Raw.id)
            .correlate(Raw)
            .scalar_subquery()
        )
        events = (
            select(func.max(RawHealthDataEvent.id))
            .where(RawHealthDataEvent.raw_id == Raw.id)
            .correlate(Raw)
            .scalar_subquery()
        )
        return self.metadata(session, query).add_columns(history, events)

    def admitted(
        self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder, digest: str
    ):
        return select(Raw.raw_json).where(
            Raw.id == target.id,
            Raw.payload_hash == digest,
            database(session).archive_type(Raw.data_type, target.data_type),
            *self.filters(session, query),
        )


@dataclass(frozen=True)
class DirectAdapter:
    provider: DirectChannel
    ownership: FromClause | None = None

    def accepts(self, native_type: str) -> bool:
        return True

    def _native_types(self, query: ArchiveQuery) -> tuple[str, ...]:
        if query.data_type is None:
            return ()
        aliases = (
            ARCHIVE_METRIC_ALIASES.get(query.data_type, {}).get(self.provider, ())
            if query.type_match is None
            else ()
        )
        return tuple(sorted({query.data_type, *aliases}))

    def metadata(
        self,
        session: AsyncSession,
        query: ArchiveQuery,
        target: RecordOrder | None = None,
        *,
        discovery: bool = False,
    ):
        types = self._native_types(query)
        records = direct_archive_metadata(
            session,
            self.provider,
            inventory=query.action == "inventory" and not discovery,
            ownership=None if discovery else self.ownership,
            discovery=discovery,
            native_types=types,
        ).subquery("archive_direct_candidate_input" if discovery else None)
        c = records.c
        selection = select(records)
        if types:
            selection = selection.where(
                or_(*(database(session).archive_type(c.data_type, name) for name in types))
            )
        if query.date_basis == "undated":
            selection = selection.where(c.source_start_time.is_(None), c.source_day.is_(None))
        elif query.action == "records":
            start, stop = query.archive_source_bounds()
            first, last = query.date_range()
            selection = selection.where(
                or_(
                    and_(
                        c.source_start_time < stop,
                        func.coalesce(c.source_end_time, c.source_start_time) >= start,
                    ),
                    c.source_day.between(first.isoformat(), last.isoformat()),
                )
            )
        if target is not None:
            selection = selection.where(
                c.id == target.id, database(session).archive_type(c.data_type, target.data_type)
            )
        return selection

    revision = metadata

    def admitted(
        self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder, digest: str
    ):
        selection = self.metadata(session, query, target)
        eligible = selection.subquery()
        versions = select(eligible.c.id).where(eligible.c.payload_hash == digest).subquery()
        return direct_archive_body(session, self.provider, versions)


_SAMPLE_ALIASES = {
    "steps": "steps",
    "sleep": "sleep",
    "daily-resting-heart-rate": "resting-heart-rate",
    "daily-heart-rate-variability": "hrv",
    "daily-oxygen-saturation": "spo2",
}


@dataclass(frozen=True)
class LocalAdapter:
    provider: Literal["manual", "demo", "plugin"]
    branches: tuple[str, ...]
    bindings: ArchiveBindings = ArchiveBindings()
    ownership: FromClause | None = None
    prepared: bool = False
    replay: tuple | None = None

    def accepts(self, native_type: str) -> bool:
        return (
            self.provider == "plugin"
            or native_type in self.branches
            or (
                self.provider == "manual"
                and "measurement" in self.branches
                and native_type in MANUAL_UNITS
            )
        )

    def members(self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder | None):
        key = target.data_type if target is not None else query.data_type
        if self.provider == "plugin":
            if not self.prepared:
                # Reads consume a prepared owner relation; an unprepared plan reads nothing.
                raise ArchiveRefusal("archive_record_unavailable")
            return (
                plugin_archive_members(
                    session,
                    self.bindings,
                    membership="owners",
                    ownership=self.ownership,
                    replay=self.replay,
                    # A single-record statement ranks only that record's identity, read from
                    # the record's own store.
                    target=(
                        (target.plugin_store, str(target.id))
                        if target is not None
                        and target.plugin_store is not None
                        and self.replay is None
                        else None
                    ),
                ),
            )
        if self.provider == "manual":
            return tuple(
                manual_archive_members(session, branch, key)
                for branch in self.branches
                if target is None or (branch == MANUAL_WORKOUT) == (key == MANUAL_WORKOUT)
            )
        return tuple(
            sample_archive_members(session, kind, ownership=self.ownership, prepared=self.prepared)
            for kind in self.branches
            if target is None or kind == key
        )

    def selections(self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder | None):
        return [
            select(member).where(*self.filters(session, query, target, member))
            for member in self.members(session, query, target)
        ]

    def filters(
        self,
        session: AsyncSession,
        query: ArchiveQuery,
        target: RecordOrder | None,
        member: FromClause,
        *,
        selected: bool = True,
    ) -> tuple:
        c = member.c
        conditions = []
        if self.provider == "plugin" and query.data_type is not None and selected:
            conditions.append(database(session).archive_type(c.data_type, query.data_type))
        if query.date_basis == "undated":
            conditions.append(c.source_start_time.is_(None))
        elif query.action == "records":
            start, stop = query.archive_source_bounds()
            conditions.extend(
                (
                    c.source_start_time < stop,
                    func.coalesce(c.source_end_time, c.source_start_time) >= start,
                )
            )
        if target is not None:
            conditions += [c.id == target.id, c.data_type == target.data_type]
            if target.plugin_store is not None:
                conditions.append(c.plugin_store == target.plugin_store)
        return tuple(conditions)

    def metadata(
        self, session: AsyncSession, query: ArchiveQuery, target: RecordOrder | None = None
    ):
        db = database(session)
        sources = []
        for selection in self.selections(session, query, target):
            c = selection.subquery().c
            version = (
                c.payload_hash
                if self.provider == "plugin"
                else (db.archive_digest(db.archive_revision_text(c.permitted)))
            )
            fields = [
                literal(self.provider).label("provider"),
                c.data_type,
                c.id,
                c.source_start_time,
                c.source_end_time,
                c.source_timezone,
                version.label("payload_hash"),
            ]
            if self.provider == "plugin":
                fields.extend(
                    c[name]
                    for name in (
                        "plugin_store",
                        "plugin_id",
                        "plugin_channel",
                        "plugin_reference",
                        "legacy_table",
                        "policy_revision",
                        "quantity_schema",
                        "event_revision",
                    )
                )
            else:
                fields.append(c.flag_revision)
            sources.append(select(*fields))
        return sources[0] if len(sources) == 1 else select(union_all(*sources).subquery())

    revision = metadata

    def admitted(
        self,
        session: AsyncSession,
        query: ArchiveQuery,
        target: RecordOrder,
        digest: str,
        *,
        legacy_table: str | None = None,
    ):
        db = database(session)
        c = self.selections(session, query, target)[0].subquery().c
        if target.plugin_store is not None:
            return plugin_archive_body(
                session,
                self.bindings,
                select(*c).where(c.payload_hash == digest),
                target.plugin_store,
                legacy_table,
            )
        version = db.archive_digest(db.archive_revision_text(c.permitted))
        return select(c.permitted.label("raw_json")).where(version == digest)


def _local_adapters(
    query: ArchiveQuery, signer: ArchiveEvidence | None
) -> tuple[LocalAdapter, ...]:
    kind = query.data_type
    sample = (
        _SAMPLE_ALIASES.get(kind, kind) if kind is not None and query.type_match is None else kind
    )
    manual = (("measurement",) if kind is None or kind in MANUAL_UNITS else ()) + (
        (MANUAL_WORKOUT,) if kind is None or kind == MANUAL_WORKOUT else ()
    )
    demo = tuple(name for name in SAMPLE_SHAPES if kind is None or name in (kind, sample))
    return (
        LocalAdapter("demo", demo),
        LocalAdapter("manual", manual),
        LocalAdapter(
            "plugin",
            (),
            plugin_archive_bindings(kind, signer=signer or archive_evidence(get_settings()))
            if query.provider in (None, "plugin")
            else ArchiveBindings(),
        ),
    )


_COMPATIBILITY_ADAPTERS = (ArchiveAdapter("google"), ArchiveAdapter("fit"))
_ADAPTERS = (*_COMPATIBILITY_ADAPTERS, DirectAdapter("garmin"), DirectAdapter("apple"))


@dataclass(frozen=True)
class _OwnershipSeed:
    shared: CTE | None
    direct: dict[DirectChannel, Select]
    demo: dict[str, Select]
    plugin: FromClause | None = None
    replay: tuple | None = None

    @property
    def applicable(self):
        return self.shared is not None or self.direct or self.demo or self.plugin is not None


@dataclass(frozen=True)
class ArchivePlan:
    query: ArchiveQuery
    adapters: tuple[ArchiveAdapter | DirectAdapter | LocalAdapter, ...]
    excluded: dict[Provider, Reason]
    first_revision: tuple[str, int] | None = None
    # Optional families whose stores this snapshot proved empty, and whether it probed them.
    absent: frozenset[str] = frozenset()
    probed: bool = False

    @property
    def widened(self) -> bool:
        return self.query.provider not in ("google", "fit")

    @property
    def includes_plugin(self) -> bool:
        return any(adapter.provider == "plugin" for adapter in self.adapters)

    @classmethod
    def from_query(
        cls, query: ArchiveQuery, *, signer: ArchiveEvidence | None = None
    ) -> "ArchivePlan":
        excluded: dict[Provider, Reason] = {}
        adapters: tuple[ArchiveAdapter | DirectAdapter | LocalAdapter, ...]
        if query.provider in ("google", "fit"):
            adapters = _COMPATIBILITY_ADAPTERS
        elif query.provider in ("garmin", "apple"):
            adapters = _ADAPTERS
        else:
            adapters = (*_ADAPTERS, *_local_adapters(query, signer))
        for adapter in adapters:
            if query.provider is not None and query.provider != adapter.provider:
                excluded[adapter.provider] = "outside_requested_provider"
            elif query.data_type is not None and (
                isinstance(adapter, LocalAdapter)
                and adapter.provider != "plugin"
                and not adapter.branches
                or not isinstance(adapter, LocalAdapter)
                and not adapter.accepts(query.data_type)
            ):
                excluded[adapter.provider] = "outside_requested_data_type"
        return cls(query, tuple(a for a in adapters if a.provider not in excluded), excluded)

    @classmethod
    def for_anchor(cls, query: ArchiveQuery, anchor: frozenset[UUID]) -> "ArchivePlan":
        """The FIT channel narrowed to the raw rows one section read resolves."""
        plan = cls.from_query(query)
        if query.provider != "fit" or not anchor:
            raise ArchiveRefusal("archive_record_unavailable")
        adapters = tuple(replace(a, anchor=anchor) for a in plan.adapters)
        return replace(plan, adapters=adapters)

    def _bind_ownership(
        self,
        session: AsyncSession,
        ownership: ArchiveFacts | FromClause,
        *,
        replay: tuple | None = None,
    ):
        relation = _ownership_input(session, ownership)
        return replace(
            self,
            adapters=tuple(
                replace(a, ownership=relation)
                if not isinstance(a, LocalAdapter)
                else replace(
                    a,
                    ownership=relation,
                    prepared=True,
                    replay=replay if a.provider == "plugin" else None,
                )
                for a in self.adapters
            ),
        )

    def _presence_probes(self) -> dict[str, ColumnElement[bool] | None]:
        """Cheap whole-store probes for the optional matchers of a read with other channels.

        A single-channel read has no unrelated population to prune, so it never probes. The
        plugin store is present exactly when the snapshot has a plugin label (``None``)."""
        if len(self.adapters) < 2:
            return {}
        probes: dict[str, ColumnElement[bool] | None] = {}
        for adapter in self.adapters:
            if adapter.provider == "apple":
                probes["apple"] = select(AppleRawRecord.id).exists()
            elif adapter.provider == "garmin":
                probes["garmin"] = select(GarminRawRecord.id).exists()
            elif isinstance(adapter, LocalAdapter) and adapter.provider == "plugin":
                probes["plugin"] = None
        return probes

    async def with_presence(self, session: AsyncSession) -> "ArchivePlan":
        """Probe optional stores and read the plugin labels, in one statement at most."""
        probes = self._presence_probes()
        plugin = next(
            (a for a in self.adapters if isinstance(a, LocalAdapter) and a.provider == "plugin"),
            None,
        )
        flags = {name: probe for name, probe in probes.items() if probe is not None}
        if plugin is None and not flags:
            return self
        columns = [literal(None, Integer).label(name) for name in flags]
        statements = []
        if flags:
            statements.append(
                select(
                    literal(0).label("tag"),
                    literal(None, String).label("domain"),
                    literal(None, String).label("label"),
                    *(cast(probe, Integer).label(name) for name, probe in flags.items()),
                )
            )
        if plugin is not None:
            await database(session).initialize_archive_revision(session)
            labels = plugin_archive_labels(session, plugin.bindings).subquery(
                "archive_plugin_labels"
            )
            statements.append(select(literal(1), labels.c.domain, labels.c.label, *columns))
        statement = statements[0] if len(statements) == 1 else union_all(*statements)
        present: set[str] = set()
        kinds: list[str] = []
        channels: list[str] = []
        # Streamed: the vocabulary is never buffered as pairs.
        for row in (await session.execute(statement)).all():
            tag, domain, label, *bits = tuple(row)
            if tag == 0:
                present.update(name for name, bit in zip(flags, bits, strict=True) if bit)
            elif isinstance(label, str):
                (kinds if domain == "kind" else channels).append(label)
        if kinds:
            present.add("plugin")
        plan = self
        if plugin is not None:
            labelled = replace(
                plugin, bindings=plugin.bindings.with_labels(sorted(kinds), sorted(channels))
            )
            plan = replace(
                plan, adapters=tuple(labelled if a is plugin else a for a in plan.adapters)
            )
        if not probes:
            return plan
        return replace(plan, absent=frozenset(probes) - present, probed=True)

    def _ownership_seed(self, session: AsyncSession):
        raw = tuple(a for a in self.adapters if isinstance(a, ArchiveAdapter))
        direct: dict[DirectChannel, Select] = {
            a.provider: a.metadata(session, self.query, discovery=True)
            for a in self.adapters
            if isinstance(a, DirectAdapter) and a.provider not in self.absent
        }
        demo = {}
        plugin = replay = None
        for adapter in self.adapters:
            if isinstance(adapter, LocalAdapter) and adapter.provider == "demo":
                for kind in adapter.branches:
                    member = sample_archive_members(session, kind, prepared=True)
                    demo[SAMPLE_SHAPES[kind].table] = select(member.c.id).where(
                        *adapter.filters(session, self.query, None, member)
                    )
            if (
                isinstance(adapter, LocalAdapter)
                and adapter.provider == "plugin"
                and "plugin" not in self.absent
            ):

                def filters(member: FromClause, output: LocalAdapter = adapter):
                    # Candidates ignore a requested plugin kind: it is applied to the owned
                    # members, so the selected kind's concealed history sets no work here.
                    return output.filters(session, self.query, None, member, selected=False)

                plugin, replay = plugin_archive_candidate_cells(session, adapter.bindings, filters)
        shared = _candidate_and_holder_keys(session, raw, self.query) if raw else None
        return _OwnershipSeed(shared, direct, demo, plugin, replay)

    async def with_ownership(self, session: AsyncSession) -> "ArchivePlan":
        plan = await self.with_presence(session)
        return await plan._prepare_ownership(session)

    async def _prepare_ownership(self, session: AsyncSession) -> "ArchivePlan":
        seed = self._ownership_seed(session)
        if not seed.applicable:
            return self
        db = database(session)
        await db.initialize_archive_revision(session)
        try:
            relations = _cell_relations(db, seed)
            discovery = await discover_archive_facts(
                session, archive_discovery_export(db, relations.complete, claims=_header_claim)
            )
            if discovery.facts is None:
                return self._fallback_ownership(session, seed, relations, discovery)
            if not discovery.facts.count:
                return self._bind_ownership(session, discovery.facts)
            return await self._resolve_ownership(session, seed, discovery.facts, discovery)
        except ArchiveOwnershipIntegrity:
            raise ArchiveRefusal("archive_record_unavailable") from None

    def _fallback_ownership(
        self,
        session: AsyncSession,
        seed: _OwnershipSeed,
        relations: "_CellRelations",
        discovery: ArchiveDiscovery,
    ):
        db = database(session)
        # These bits describe the entire matching relation, including rows beyond the probe.
        narrowed = replace(
            seed,
            direct={p: query for p, query in seed.direct.items() if p in discovery.families},
            demo=seed.demo if discovery.demo else {},
            plugin=seed.plugin if discovery.plugin else None,
            replay=seed.replay if discovery.plugin else None,
        )
        if narrowed != seed and narrowed.applicable:
            relations = _cell_relations(db, narrowed)
        dispositions = _ownership_dispositions(
            db, narrowed, relations.cells, discovery, core=relations.core
        )
        return self._bind_ownership(session, dispositions, replay=narrowed.replay)

    async def _resolve_ownership(
        self,
        session: AsyncSession,
        seed: _OwnershipSeed,
        facts: ArchiveFacts,
        discovery: ArchiveDiscovery,
    ):
        db = database(session)
        cells = (
            db.archive_fact_relation(facts.encoded, CELLS)
            .cte("archive_bound_cells")
            .prefix_with("MATERIALIZED")
        )
        dispositions = _ownership_dispositions(db, seed, cells, discovery)
        gate = archive_ownership_valid(dispositions)
        fallback = self._bind_ownership(session, dispositions, replay=seed.replay)
        summary = archive_population_summary(fallback.adapters[0].revision(session, self.query), db)
        result = archive_revision_with_owners(summary, dispositions, gate)
        (digest, count), ownership = await finish_archive_revision(session, result)
        plan = self._bind_ownership(session, ownership) if ownership is not None else fallback
        return replace(plan, first_revision=(digest or _EMPTY_REVISION, count))

    def scope(self) -> dict:
        surface = "archive_inventory" if self.query.action == "inventory" else "archive_records"
        return provider_scope(
            part(surface, (a.provider for a in self.adapters), self.excluded)
        ).model_dump(mode="json")

    def fingerprint(self) -> str:
        return self.query_fingerprint(self.query)

    @staticmethod
    def query_fingerprint(query: ArchiveQuery) -> str:
        civil = [
            value.isoformat() if value is not None else None
            for value in (query.start_date, query.end_date)
        ]
        fields = [
            ARCHIVE_PROTOCOL,
            query.action,
            query.provider,
            query.data_type,
            (query.date_basis or "source") if query.action == "records" else None,
            civil,
            query.timezone,
        ]
        if query.type_match is not None:
            fields.append(query.type_match)
        return _digest(fields)

    async def revision(self, session: AsyncSession) -> str:
        dialect = database(session)
        known: dict[int, tuple[str, int]] = {}
        pending = []
        for index, adapter in enumerate(self.adapters):
            if index == 0 and self.first_revision is not None:
                known[index] = self.first_revision
            elif adapter.provider in self.absent:
                # The probed store is empty in this snapshot: the empty population.
                known[index] = (_EMPTY_REVISION, 0)
            else:
                pending.append(index)
        paired = [i for i in pending if not isinstance(self.adapters[i], LocalAdapter)][:2]
        if self.probed and not self.absent and len(paired) == 2:
            # The presence probe's statement is paid for by summarizing two inputs at once.
            known.update(await _paired_revisions(session, self, paired))
            pending = [i for i in pending if i not in paired]
        for index in pending:
            known[index] = await dialect.archive_revision(
                session, self.adapters[index].revision(session, self.query)
            )
        parts = [[a.provider, *known[i]] for i, a in enumerate(self.adapters)]
        return _digest(["archive-inputs", 1, parts])

    def admitted(
        self,
        session: AsyncSession,
        target: RecordOrder,
        digest: str,
        *,
        legacy_table: str | None = None,
    ):
        for adapter in self.adapters:
            if adapter.provider == target.provider and adapter.accepts(target.data_type):
                if isinstance(adapter, LocalAdapter):
                    return adapter.admitted(
                        session, self.query, target, digest, legacy_table=legacy_table
                    )
                return adapter.admitted(session, self.query, target, digest)
        raise ArchiveRefusal("invalid_cursor")


_EMPTY_REVISION = hashlib.sha256(b"empty/1").hexdigest()


async def _paired_revisions(session: AsyncSession, plan: ArchivePlan, slots: list[int]):
    db = database(session)
    await db.initialize_archive_revision(session)
    summaries = [
        archive_population_summary(plan.adapters[i].revision(session, plan.query), db).subquery()
        for i in slots
    ]
    statement = union_all(
        *(
            select(literal(slot).label("slot"), summary.c.digest, summary.c.population)
            for slot, summary in zip(slots, summaries, strict=True)
        )
    )
    found = {i: (_EMPTY_REVISION, 0) for i in slots}
    for slot, digest, population in (await session.execute(statement)).all():
        found[slot] = (digest, int(population))
    return found


def _candidate_and_holder_keys(
    session: AsyncSession, adapters: tuple[ArchiveAdapter, ...], query: ArchiveQuery
):
    filters = or_(*(and_(*a.candidate_filters(session, query)) for a in adapters))
    candidates = (
        select(Raw.id).where(filters, _intrinsically_live(Raw)).cte("archive_shared_candidates")
    )
    link = RawHealthDataSupersession
    holder = aliased(Raw)
    linked = (
        select(link.new_raw_id.label("id"))
        .join(candidates, candidates.c.id == link.old_raw_id)
        .join(holder, holder.id == link.new_raw_id)
        .where(text(in_force_sql(link.__tablename__)), _intrinsically_live(holder))
    )
    return union_all(select(candidates.c.id), linked).cte("archive_shared_candidate_and_holder_ids")


def _quarantined_rows(db: PostgreSQL, seed: _OwnershipSeed, model: str, *, filtered: bool):
    """One table's quarantined rows with the indicators its own row determines."""
    table = Base.metadata.tables[model]
    c = table.c
    physical = c.google_data_point_id
    subtype = next((c[name] for name in ("metric_type", "data_type") if name in c), None)
    core = seed.shared is not None or bool(seed.direct)
    demo_mark = (
        demo_marks(table)
        if core and model in {shape.table for shape in SAMPLE_SHAPES.values()}
        else literal(False)
    )
    direct = or_(
        literal(False),
        *(
            _family_claim(provider, model, physical)
            for provider in seed.direct
            if model in archive_direct_models(provider)
        ),
    )
    demo = c.id.in_(seed.demo[model]) if model in seed.demo else literal(False)
    selection = select(
        c.id.label("native_id"),
        db.archive_uuid_text(c.id).label("id"),
        physical.label("physical_key"),
        literal(model).label("model"),
        cast(demo_mark, Integer).label("demo_mark"),
        (subtype if subtype is not None else literal(None, String)).label("subtype"),
        c.provider,
        cast(_direct_projection(table), Integer).label("direct_writer"),
        cast(demo, Integer).label("demo_candidate"),
        cast(direct, Integer).label("direct_input"),
    ).where(c.is_quarantined.is_(True))
    if filtered:
        # Without shared candidates every relevant cell is identified by its own row.
        plugin = plugin_output_claim(table) if seed.plugin is not None else literal(False)
        selection = selection.where(or_(direct, demo, plugin))
    return selection


def _ownership_cells(seed: _OwnershipSeed, db: PostgreSQL):
    tables = (
        set(NORMALIZED_TABLES)
        if seed.shared is not None or seed.plugin is not None
        else set().union(seed.demo, *(archive_direct_models(provider) for provider in seed.direct))
    )
    shared_keys = None
    if seed.shared is not None:
        shared_keys = (
            select(Raw.google_data_point_id.label("physical_key"))
            .join(seed.shared, seed.shared.c.id == Raw.id)
            .distinct()
            .cte("archive_shared_candidate_keys")
            .prefix_with("MATERIALIZED")
        )
    core = seed.shared is not None or bool(seed.direct)
    claims = core or seed.plugin is not None
    branches = [
        _quarantined_rows(db, seed, model, filtered=shared_keys is None) for model in sorted(tables)
    ]
    # One reference to the shared keys for all tables: a test engine expands a CTE per reference.
    rows = union_all(*branches).subquery("archive_quarantined_rows")
    r = rows.c
    source: FromClause = rows
    shared: ColumnElement[bool] = literal(False)
    if shared_keys is not None:
        source = rows.outerjoin(shared_keys, shared_keys.c.physical_key == r.physical_key)
        shared = shared_keys.c.physical_key.is_not(None)
    # Any ledger claim on the exact cell, probed once for every table: the local claim of a
    # core owner and a superset of the verified plugin candidates joined outside this relation.
    ledger = (
        plugin_output_claim(LedgerCell(r.model, r.physical_key, r.native_id))
        if claims
        else literal(False)
    )
    flags = (
        select(
            r.id,
            r.physical_key,
            r.model,
            r.demo_mark,
            cast(ledger, Integer).label("ledger_claim"),
            r.subtype,
            r.provider,
            r.direct_writer,
            r.demo_candidate,
            cast(or_(r.direct_input == 1, shared), Integer).label("core_input"),
        )
        .select_from(source)
        .subquery("archive_quarantined_cells")
    )
    f = flags.c
    local = or_(f.ledger_claim == 1, f.demo_mark == 1) if core else literal(False)
    plugin = f.ledger_claim == 1 if seed.plugin is not None else literal(False)
    return (
        select(
            f.id,
            f.physical_key,
            f.model,
            cast(local, Integer).label("local_claim"),
            f.subtype,
            f.provider,
            f.direct_writer,
            f.demo_candidate,
            f.core_input,
        )
        .where(or_(f.core_input == 1, f.demo_candidate == 1, plugin))
        .cte("archive_quarantine_discovery")
        .prefix_with("MATERIALIZED")
    )


def _family_claim(family: str, model: str | ColumnElement[str], key: ColumnElement[str]):
    """The cells a direct family's resolver can attribute: its key prefix, or for Garmin a
    heart key its heart set recorded exactly. Discovery, family activation and the complete
    SQL path share this definition, so the complete dispositions equal those of C."""
    prefixed = func.substr(key, 1, len(family) + 1) == f"{family}:"
    if family != "garmin":
        return prefixed
    return or_(prefixed, recorded_heart_cell(model, key))


def _family_cells(db: PostgreSQL, families: tuple[DirectChannel, ...]):
    """Every quarantined cell a direct owner of these families can claim.

    A cell enters through ``_family_claim``: a family key prefix in that family's models, or
    for Garmin also a heart cell whose exact key a Garmin heart set recorded, with no prefix.
    The resolver's writer probes match no other cell, so on the complete SQL path this small
    relation replaces the matched cells."""
    branches = []
    samples = {shape.table for shape in SAMPLE_SHAPES.values()}
    for model in sorted(set().union(*(archive_direct_models(f) for f in families))):
        table = Base.metadata.tables[model]
        c = table.c
        physical = c.google_data_point_id
        subtype = next((c[name] for name in ("metric_type", "data_type") if name in c), None)
        prefixed = or_(
            *(
                _family_claim(family, model, physical)
                for family in families
                if model in archive_direct_models(family)
            )
        )
        branches.append(
            select(
                c.id.label("native_id"),
                db.archive_uuid_text(c.id).label("id"),
                physical.label("physical_key"),
                literal(model).label("model"),
                cast(demo_marks(table) if model in samples else literal(False), Integer).label(
                    "demo_mark"
                ),
                (subtype if subtype is not None else literal(None, String)).label("subtype"),
                c.provider,
                cast(_direct_projection(table), Integer).label("direct_writer"),
            ).where(c.is_quarantined.is_(True), prefixed)
        )
    rows = union_all(*branches).subquery("archive_quarantined_family_rows")
    r = rows.c
    ledger = plugin_output_claim(LedgerCell(r.model, r.physical_key, r.native_id))
    return (
        select(
            r.id,
            r.physical_key,
            r.model,
            cast(or_(r.demo_mark == 1, ledger), Integer).label("local_claim"),
            r.subtype,
            r.provider,
            r.direct_writer,
        )
        .cte("archive_family_quarantine_cells")
        .prefix_with("MATERIALIZED")
    )


def _shared_cell_claim(cells: CTE):
    c = cells.c
    native = []
    local = []
    scalar = case(FIT_NORMALIZED, value=Raw.data_type, else_=Raw.data_type)
    for model, types in NORMALIZED_TABLES.items():
        fit_native = tuple(key for key, normalized in FIT_NORMALIZED.items() if normalized in types)
        physical = Raw.data_type.in_((*types, *fit_native)) if types else c.subtype == scalar
        local.append(and_(c.model == model, physical))
        compatible = _projection_type(Raw, model, types, c.subtype, c.provider)
        native.append(and_(c.model == model, compatible))
    return or_(
        and_(c.direct_writer == 0, or_(_cross_channel_key(Raw), *native)),
        and_(c.local_claim == 1, or_(*local)),
    )


def _shared_cell_candidates(seed: CTE, cells: CTE):
    c = cells.c
    # A shared key that a direct family can claim: the same family claim as the direct
    # matchers use, including a heart key a Garmin heart set recorded without the prefix.
    direct_key = or_(
        *(
            and_(
                c.model.in_(sorted(archive_direct_models(family))),
                _family_claim(family, c.model, c.physical_key),
            )
            for family in ("apple", "garmin")
        )
    )
    return (
        select(c.id, c.model)
        .select_from(cells)
        .join(Raw, Raw.google_data_point_id == c.physical_key)
        .join(seed, seed.c.id == Raw.id)
        .where(or_(direct_key, _shared_cell_claim(cells)))
        .distinct()
    )


@dataclass(frozen=True)
class _CellRelations:
    """The quarantined cells a read can involve, in three SQL forms of the same snapshot.

    ``cells`` holds every quarantined cell with a direct prefix, a shared candidate or holder
    key, demo membership or a plugin ledger claim; ``core`` its subset a core owner can claim;
    ``complete`` the matched relation C that the discovery export transports. Each owner
    disposition is a function of a cell's own key, model and claimants, so the complete SQL
    dispositions can read ``cells``/``core`` directly and never repeat the matchers that only
    decide which cells enter the bounded export."""

    cells: CTE
    core: CTE
    complete: CTE


def _cell_relations(db: PostgreSQL, seed: _OwnershipSeed) -> _CellRelations:
    cells = _ownership_cells(seed, db)
    c = cells.c
    # The core matchers read only the cells a core candidate can own, once per family.
    core_cells = (
        select(*(c[name] for name, _ in CELLS[:-2]))
        .where(c.core_input == 1)
        .cte("archive_core_quarantine_cells")
        .prefix_with("MATERIALIZED")
    )
    branches = archive_direct_candidate_cells(db, core_cells, seed.direct)
    if seed.shared is not None:
        branches.append(_shared_cell_candidates(seed.shared, core_cells))
    selection = select(*(c[name] for name, _ in CELLS[:-2]))
    core: ColumnElement[bool] = literal(False)
    plugin: ColumnElement[bool] = literal(False)
    if branches:
        union = branches[0] if len(branches) == 1 else union_all(*branches)
        matches = union.subquery("archive_matching_quarantine_cells")
        matched = select(matches.c.id, matches.c.model).distinct().subquery("archive_matched_cells")
        selection = selection.outerjoin(
            matched, and_(matched.c.id == c.id, matched.c.model == c.model)
        )
        core = matched.c.id.is_not(None)
    if seed.plugin is not None:
        p = seed.plugin.c
        claimed = (
            select(p.id, p.model, p.physical_key).distinct().subquery("archive_plugin_cell_keys")
        )
        selection = selection.outerjoin(
            claimed,
            and_(
                claimed.c.id == c.id,
                claimed.c.model == c.model,
                claimed.c.physical_key == c.physical_key,
            ),
        )
        plugin = claimed.c.id.is_not(None)
    complete = (
        selection.add_columns(
            cast(plugin, Integer).label("plugin_candidate"),
            cast(core, Integer).label("core_candidate"),
        )
        .where(or_(core, c.demo_candidate == 1, plugin))
        .cte("archive_complete_cells")
        .prefix_with("MATERIALIZED")
    )
    return _CellRelations(cells, core_cells, complete)


def _ownership_discovery(db: PostgreSQL, seed: _OwnershipSeed):
    return archive_discovery_export(db, _cell_relations(db, seed).complete, claims=_header_claim)


def _header_claim(family: str, c: ReadOnlyColumnCollection):
    return _family_claim(family, c.model, c.physical_key)


def _shared_denials(db: PostgreSQL, seed: CTE, cells: CTE, direct_keys: CTE | None):
    c = cells.c
    direct = (
        literal(False)
        if direct_keys is None
        else Raw.google_data_point_id.in_(select(direct_keys.c.physical_key))
    )
    return (
        select(
            literal("shared").label("provider"),
            db.archive_uuid_text(Raw.id).label("raw_id"),
            literal(1).label("ambiguous"),
        )
        .join(seed, seed.c.id == Raw.id)
        .join(cells, c.physical_key == Raw.google_data_point_id)
        .where(or_(_shared_cell_claim(cells), direct))
        .distinct()
    )


def _direct_dispositions(held: CTE, candidates: dict[DirectChannel, Select]):
    c = held.c
    branches = [
        select(
            literal(provider).label("provider"),
            query.with_only_columns(query.selected_columns.id).subquery().c.id,
        )
        for provider, query in candidates.items()
    ]
    applicable = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery(
        "archive_direct_candidate_ids"
    )
    # One reference to the dispositions: a test engine expands a CTE once per reference.
    return (
        select(
            c.provider,
            cast(c.raw_id, String).label("raw_id"),
            func.max(c.ambiguous).label("ambiguous"),
        )
        .join(
            applicable,
            and_(applicable.c.provider == c.provider, applicable.c.id == c.raw_id),
        )
        .group_by(c.provider, c.raw_id)
    )


def _ownership_dispositions(
    db: PostgreSQL,
    seed: _OwnershipSeed,
    cells: CTE,
    discovery: ArchiveDiscovery,
    *,
    core: CTE | None = None,
):
    """The complete owner dispositions D of ``cells``.

    With ``core`` (the complete SQL path) the resolver and the shared denials read every
    quarantined cell a core owner can claim; a candidate's dispositions there are the same as
    over the matched relation C, because a cell with a candidate owner or a candidate's key is
    in C by the definition of its matchers."""
    families: tuple[DirectChannel, ...] = tuple(
        family for family in ("apple", "garmin") if family in discovery.families
    )
    keys = held = None
    if families:
        claimed = (
            _family_cells(db, families)
            if core is not None
            else select(cells)
            .where(cells.c.core_candidate == 1)
            .cte("archive_direct_candidate_facts")
        )
        keys, held = resolve_direct_archive_cells(db, families, claimed)
    statements = []
    c = cells.c
    if seed.shared is not None:
        statements.append(_shared_denials(db, seed.shared, cells if core is None else core, keys))
    if held is not None and seed.direct:
        statements.append(_direct_dispositions(held, seed.direct))
    if seed.demo:
        statements.append(
            select(
                (literal("demo-") + c.model).label("provider"),
                c.id.label("raw_id"),
                literal(1).label("ambiguous"),
            ).where(c.demo_candidate == 1)
        )
    if discovery.plugin and seed.plugin is not None:
        member = seed.plugin.c
        # Joining a candidate's output to the cell is what makes it a plugin candidate.
        statements.append(
            select(member.provider, member.raw_id, literal(1).label("ambiguous"))
            .join(
                cells,
                and_(
                    c.id == member.id,
                    c.model == member.model,
                    c.physical_key == member.physical_key,
                ),
            )
            .where(c.plugin_candidate == 1 if "plugin_candidate" in c else true())
            .distinct()
        )
    if not statements:
        statements.append(
            select(*(literal(None, kind).label(name) for name, kind in DISPOSITIONS)).where(
                literal(False)
            )
        )
    statement = statements[0] if len(statements) == 1 else union_all(*statements)
    return statement.cte("archive_owner_dispositions").prefix_with("MATERIALIZED")


def metric_aliases(provider: Channel, native_type: str) -> list[str]:
    if provider == "demo":
        return sorted(alias for alias, kind in _SAMPLE_ALIASES.items() if native_type == kind)
    return sorted(
        alias
        for alias, providers in ARCHIVE_METRIC_ALIASES.items()
        if native_type in providers.get(provider, (alias,) if provider == "google" else ())
    )


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _union_source(
    adapter: ArchiveAdapter | DirectAdapter | LocalAdapter, selection: Select, include_plugin: bool
):
    source = selection.subquery()
    c = source.c
    direct = isinstance(adapter, DirectAdapter)
    statement = select(
        c.provider,
        c.data_type,
        (literal(None, Uuid) if direct else c.id).label("uuid_id"),
        (c.id if direct else literal(None, BigInteger)).label("integer_id"),
        c.source_start_time,
        c.source_end_time,
        c.source_timezone,
        c.payload_hash,
        (c.source_day if direct else literal(None, String)).label("source_day"),
        (c.projection_quarantined if direct else literal(False)).label("projection_quarantined"),
        (c.apple_channel if direct else literal(None, String)).label("apple_channel"),
        (c.apple_kind if direct else literal(None, String)).label("apple_kind"),
        (c.apple_unsafe if direct else literal(False)).label("apple_unsafe"),
    )
    if include_plugin:
        statement = statement.add_columns(
            *(
                (c[name] if adapter.provider == "plugin" else literal(None, String)).label(name)
                for name in (
                    "plugin_store",
                    "plugin_id",
                    "plugin_channel",
                    "plugin_reference",
                    "legacy_table",
                )
            )
        )
    return statement


def _list_source(session: AsyncSession, plan: ArchivePlan):
    sources = []
    for adapter in plan.adapters:
        selection = adapter.metadata(session, plan.query)
        sources.append(
            _union_source(adapter, selection, plan.includes_plugin) if plan.widened else selection
        )
    raw = (sources[0] if len(sources) == 1 else union_all(*sources)).subquery()
    if plan.query.action == "records":
        return raw
    c = raw.c
    kind = database(session).archive_order(c.data_type)
    undated = c.source_start_time.is_(None)
    if plan.widened:
        undated = and_(undated, c.source_day.is_(None))
    groups = select(
        c.provider,
        kind.label("data_type"),
        func.count().label("count"),
        func.min(c.source_start_time).label("first"),
        func.max(c.source_start_time).label("last"),
        func.count().filter(undated).label("undated_count"),
    )
    if plan.widened:
        groups = groups.add_columns(
            func.min(c.source_day).label("first_source_day"),
            func.max(c.source_day).label("last_source_day"),
            func.max(case((c.apple_unsafe, 1), else_=0)).label("apple_unsafe"),
        )
    return groups.group_by(c.provider, kind).subquery()


@dataclass(frozen=True)
class _Sort:
    provider: ColumnElement
    kind: ColumnElement
    start: ColumnElement | None
    identifier: ColumnElement | None
    source_day: ColumnElement | None
    direct_identifier: ColumnElement | None
    plugin_store: ColumnElement | None

    @classmethod
    def for_source(cls, session: AsyncSession, source: FromClause) -> "_Sort":
        order = database(session).archive_order
        c = source.c
        return cls(
            order(c.provider),
            order(c.data_type),
            c.get("source_start_time"),
            c.get("id", c.get("uuid_id")),
            c.get("source_day"),
            c.get("integer_id"),
            order(c.plugin_store) if "plugin_store" in c else None,
        )

    def columns(self) -> tuple:
        if self.start is None:
            return self.provider, self.kind
        timed = (self.start.asc().nulls_last(),)
        stream = (self.provider, self.kind, self.identifier)
        if self.source_day is None:
            return timed + stream
        fields = (*timed, self.source_day.asc().nulls_last(), *stream, self.direct_identifier)
        return fields if self.plugin_store is None else (*fields, self.plugin_store)

    def seek(self, last: StreamOrder) -> tuple:
        stream_equal = and_(self.provider == last.provider, self.kind == last.data_type)
        stream_after = or_(
            self.provider > last.provider,
            and_(self.provider == last.provider, self.kind > last.data_type),
        )
        if not isinstance(last, RecordOrder):
            return stream_equal, stream_after
        if self.start is None or self.identifier is None:
            raise ArchiveRefusal("invalid_cursor")
        start = last.start
        time_equal = self.start.is_(None) if start is None else self.start == start
        identifier = self.identifier if isinstance(last.id, UUID) else self.direct_identifier
        if identifier is None:
            raise ArchiveRefusal("invalid_cursor")
        tie_after = or_(stream_after, and_(stream_equal, identifier > last.id))
        tie_equal = and_(stream_equal, identifier == last.id)
        if last.plugin_store is not None and self.plugin_store is not None:
            tie_after = or_(tie_after, and_(tie_equal, self.plugin_store > last.plugin_store))
            tie_equal = and_(tie_equal, self.plugin_store == last.plugin_store)
        if self.source_day is not None:
            day = last.source_day.isoformat() if last.source_day else None
            if day is None:
                day_equal = self.source_day.is_(None)
                tie_after = and_(day_equal, tie_after)
            else:
                day_equal = self.source_day == day
                tie_after = or_(
                    self.source_day.is_(None), self.source_day > day, and_(day_equal, tie_after)
                )
            tie_equal = and_(day_equal, tie_equal)
        time_after = or_(self.start.is_(None), self.start > start) if start is not None else None
        return (
            and_(time_equal, tie_equal),
            or_(time_after, and_(time_equal, tie_after))
            if time_after is not None
            else and_(time_equal, tie_after),
        )


async def candidates(
    session: AsyncSession, plan: ArchivePlan, position: Position | None
) -> list[ArchiveStream | ArchiveRecord]:
    if not plan.adapters:
        return []
    source = _list_source(session, plan)
    guarded = plan.query.action == "inventory" and any(a.provider == "apple" for a in plan.adapters)
    if guarded:
        source = select(source).cte("archive_inventory_groups").prefix_with("MATERIALIZED")
    order = _Sort.for_source(session, source)
    statement = select(source).order_by(*order.columns()).limit(plan.query.limit + 1)
    if isinstance(position, InventoryPosition | RecordsPosition):
        equal, after = order.seek(position.last)
        count, exists = (
            await session.execute(
                select(func.count(), func.count().filter(equal)).select_from(source).where(~after)
            )
        ).one()
        if count != position.ordinal or exists != 1:
            raise ArchiveRefusal("invalid_cursor")
        statement = statement.where(after)
    elif plan.query.offset:
        statement = statement.offset(plan.query.offset)
    if guarded:
        statement = _guarded_inventory(session, source, statement)
    rows = (await session.execute(statement)).mappings().all()
    if guarded:
        if any(row["apple_conflict"] for row in rows):
            raise ArchiveRefusal("archive_record_unavailable")
        rows = [row for row in rows if row["provider"] is not None]
    if position is not None and not rows:
        raise ArchiveRefusal("invalid_cursor")
    convert = ArchiveStream.from_row if plan.query.action == "inventory" else ArchiveRecord.from_row
    return [convert(row) for row in rows]


def _guarded_inventory(session: AsyncSession, source: FromClause, statement: Select):
    conflict = select(
        select(source.c.provider).where(source.c.apple_unsafe > 0).exists().label("apple_conflict")
    ).subquery()
    page = statement.subquery()
    return (
        select(page, conflict.c.apple_conflict)
        .select_from(conflict.outerjoin(page, true()))
        .order_by(*_Sort.for_source(session, page).columns())
    )


async def target_row(
    session: AsyncSession, plan: ArchivePlan, target: RecordOrder
) -> ArchiveRecord:
    for adapter in plan.adapters:
        if adapter.provider == target.provider and adapter.accepts(target.data_type):
            row = (
                (await session.execute(adapter.metadata(session, plan.query, target)))
                .mappings()
                .one_or_none()
            )
            if row is not None:
                record = ArchiveRecord.from_row(row)
                if record.order == target:
                    return record
    raise ArchiveRefusal("invalid_cursor")
