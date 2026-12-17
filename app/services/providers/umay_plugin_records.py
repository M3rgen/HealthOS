"""Host-authorized archive discovery for committed plugin record versions."""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    FromClause,
    Select,
    String,
    Table,
    Text,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    or_,
    select,
    tuple_,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.selectable import CompoundSelect, NamedFromClause

from app.core.archive_evidence import ArchiveEvidence, LabelDomain
from app.core.plugin_paths import PLUGIN_ID
from app.core.plugin_types import LegacySourceBinding
from app.db.base import Base
from app.db.dialect import PostgreSQL, database
from app.models.eligibility import NORMALIZED_TABLES
from app.models.plugin_archive import PluginLegacyArchive, PluginObservation, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.plugins import InstalledPlugin
from app.services.archive import archive_replay_metadata


@dataclass(frozen=True)
class RetainedRecords:
    binding: LegacySourceBinding
    rows: NamedFromClause
    pk: str
    reference: Callable[[ColumnElement], ColumnElement]
    kinds: frozenset[str] | None = None
    channels: frozenset[str] | None = None
    outputs: FromClause | None = None
    physical_table: str | None = None

    @property
    def table_name(self) -> str:
        return self.physical_table or self.rows.name


@dataclass(frozen=True)
class PluginLabels:
    """Every raw plugin kind and channel an eligible record of one snapshot uses, with its
    public code.

    The codes are computed here, in the application. SQL receives each domain's map as one
    JSON value, so the bind count does not grow with the vocabulary, and never key material."""

    kinds: tuple[tuple[str, str], ...] = ()
    channels: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(
        cls, kinds: Iterable[str], channels: Iterable[str], signer: ArchiveEvidence
    ) -> "PluginLabels":
        return cls(
            tuple((kind, _public_code("kind", kind, ("quantity",), signer)) for kind in kinds),
            tuple((name, _public_code("channel", name, _CHANNELS, signer)) for name in channels),
        )

    def relation(self, db: PostgreSQL, domain: LabelDomain) -> FromClause:
        pairs = self.kinds if domain == "kind" else self.channels
        encoded = json.dumps(
            [{"a": raw, "b": code} for raw, code in pairs],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return db.archive_fact_relation(encoded, (("raw", String), ("code", String))).subquery()

    def code(self, db: PostgreSQL, domain: LabelDomain, label: ColumnElement) -> ColumnElement:
        """The public code this domain's bound map gives ``label`` (NULL: not eligible)."""
        return db.archive_label_code(self.relation(db, domain), label)


@dataclass(frozen=True)
class ArchiveBindings:
    retained: tuple[RetainedRecords, ...] = ()
    quantities: frozenset[tuple[str, str, str]] = frozenset()
    public_kind: str | None = None
    signer: ArchiveEvidence | None = field(default=None, repr=False)
    labels: PluginLabels | None = None

    def with_labels(self, kinds: Iterable[str], channels: Iterable[str]) -> "ArchiveBindings":
        return replace(self, labels=PluginLabels.of(kinds, channels, self.evidence))

    @property
    def codes(self) -> PluginLabels:
        if self.labels is None:
            raise ValueError("Unprepared plugin archive labels")
        return self.labels

    def for_kind(
        self, kind: str | None, *, signer: ArchiveEvidence | None = None
    ) -> "ArchiveBindings":
        # The requested kind never narrows the bound sources: the statements for a code that
        # matches and for one that does not have the same shape.
        signer = signer or self.signer
        if kind is not None and signer is None:
            raise ValueError("Missing archive evidence signer")
        return ArchiveBindings(self.retained, self.quantities, kind, signer)

    @property
    def evidence(self) -> ArchiveEvidence:
        if self.signer is None:
            raise ValueError("Missing archive evidence signer")
        return self.signer

    def retained_evidence(self, identifier: UUID) -> tuple[Select, ...]:
        candidates = []
        mapping = PluginLegacyArchive.__table__.c
        for spec in self.retained:
            if spec.table_name not in _CORE_TABLES:
                source, filters = _retained_parts(spec)
                candidates.append(
                    select(mapping.content_hash, cast(spec.rows.c.body, Text))
                    .select_from(source)
                    .where(mapping.id == str(identifier), *filters, _retained_match(spec))
                )
        return tuple(candidates)


HOST_BINDINGS = ArchiveBindings()
_CORE_TABLES: Final = frozenset(
    {
        *NORMALIZED_TABLES,
        "raw_health_data",
        "garmin_raw_records",
        "apple_raw_records",
        "manual_measurements",
        "manual_workouts",
    }
)
_CHANNELS: Final = ("default", "delivery", "export")
_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_HASH = r"^[0-9a-f]{64}$"


def plugin_archive_bindings(
    kind: str | None, *, signer: ArchiveEvidence | None = None
) -> ArchiveBindings:
    return HOST_BINDINGS.for_kind(kind, signer=signer)


def _public_code(
    domain: LabelDomain, value: str, allowed: tuple[str, ...], signer: ArchiveEvidence
):
    return value if value in allowed else signer.label(domain, value)


def _public_kind(value: str, signer: ArchiveEvidence) -> str:
    return _public_code("kind", value, ("quantity",), signer)


_PRIVATE_CODE: Final = re.compile("kind-[0-9a-f]{64}")


def _selector_scope(kind: str | None) -> ColumnElement[bool] | None:
    """What a requested kind narrows before replay, ranking and ownership.

    Nothing when the value could name a plugin record (``quantity`` or an issued code): the
    selector is applied to owned members afterwards, so the work done for a kind never depends
    on its superseded versions or withheld winners. Everything when it cannot.
    """
    if kind is None or kind == "quantity" or _PRIVATE_CODE.fullmatch(kind):
        return None
    return false()


def _quantity_schema(bindings: ArchiveBindings, columns: ReadOnlyColumnCollection):
    return or_(
        literal(False),
        *(
            and_(columns.plugin_id == owner, columns.channel == channel, columns.raw_kind == kind)
            for owner, channel, kind in sorted(bindings.quantities)
        ),
    )


def _retained_parts(spec: RetainedRecords):
    old = spec.rows.c
    mapping = PluginLegacyArchive.__table__
    m = mapping.c
    key = cast(old[spec.pk], String)
    match = m.legacy_pk == key
    filters = [
        m.plugin_id == spec.binding.plugin_id,
        m.evidence_type == "record",
        m.legacy_table == spec.table_name,
    ]
    if spec.kinds is not None:
        filters.append(m.kind.in_(spec.kinds))
    if spec.channels is not None:
        filters.append(m.channel.in_(spec.channels))
    return mapping.outerjoin(spec.rows, match), filters


def _retained_match(spec: RetainedRecords):
    mapping = PluginLegacyArchive.__table__.c
    row = spec.rows.c
    canonical = spec.reference(cast(row[spec.pk], String))
    return and_(
        mapping.channel == row.channel,
        mapping.kind == row.kind,
        mapping.source_key == row.key,
        mapping.content_hash == row.body_sha256,
        mapping.canonical_record_id == canonical,
    )


def _retained_versions(db: PostgreSQL, spec: RetainedRecords, bindings: ArchiveBindings):
    mapping = PluginLegacyArchive.__table__.c
    row = spec.rows.c
    source, filters = _retained_parts(spec)
    if (scope := _selector_scope(bindings.public_kind)) is not None:
        filters.append(scope)
    verified = _retained_match(spec)
    hashes = db.archive_legacy_hashes(
        select(mapping.id, row.body).select_from(source).where(*filters, verified)
    )
    p = PluginRecord.__table__.c
    native_time = (
        select(p.received_at)
        .where(
            p.plugin_id == mapping.plugin_id,
            p.channel == mapping.channel,
            p.kind == mapping.kind,
            p.source_key == mapping.source_key,
            p.content_hash == mapping.content_hash,
        )
        .scalar_subquery()
    )
    return (
        select(
            mapping.id,
            mapping.plugin_id,
            mapping.kind.label("raw_kind"),
            mapping.channel,
            mapping.source_key,
            mapping.content_hash,
            func.coalesce(row.first_seen_at, native_time).label("received_at"),
            row.start_time,
            row.end_time,
            literal(None, String).label("source_timezone"),
            literal(True).label("legacy"),
            cast(row[spec.pk], BigInteger).label("legacy_order"),
            mapping.canonical_record_id,
            func.coalesce(hashes.c.digest == mapping.content_hash, False).label("verified"),
            literal(spec.table_name, Text).label("legacy_table"),
        )
        .select_from(source.outerjoin(hashes, hashes.c.id == mapping.id))
        .where(*filters)
    )


_IDENTITY = ("plugin_id", "channel", "raw_kind", "source_key")


def _identity(
    candidate: ReadOnlyColumnCollection, winner: ReadOnlyColumnCollection, *, version: bool = False
):
    names = _IDENTITY
    if version:
        names = (*names, "content_hash")
    return and_(*(candidate[name] == winner[name] for name in names))


def _effective_events(db: PostgreSQL, versions: FromClause):
    """The newest deletion or return observation of every version, ranked in one pass."""
    version = versions.c
    observation = PluginObservation.__table__.c
    identity = tuple(version[name] for name in (*_IDENTITY, "content_hash"))
    # Two equality joins (native record, legacy record) instead of one OR condition, so
    # each side hashes on the version ID rather than comparing every pair.
    links = union_all(
        *(
            select(*identity, observation.id.label("event_id"), observation.created_at)
            .select_from(
                versions.join(
                    PluginObservation.__table__,
                    and_(observation.plugin_id == version.plugin_id, *link),
                )
            )
            .where(version.verified, observation.event.in_(("source_deleted", "source_returned")))
            for link in (
                (version.legacy.is_(False), observation.record_id == version.id),
                (
                    version.legacy.is_(True),
                    observation.legacy_record_id == version.id,
                    observation.legacy_record_type == "record",
                ),
            )
        )
    ).subquery()
    key = tuple(links.c[name] for name in (*_IDENTITY, "content_hash"))
    ranked = select(
        *key,
        links.c.event_id,
        func.row_number()
        .over(
            partition_by=key,
            order_by=(links.c.created_at.desc(), db.archive_order(links.c.event_id).desc()),
        )
        .label("event_rank"),
    ).subquery()
    return (
        select(ranked)
        .where(ranked.c.event_rank == 1)
        .cte("p11_plugin_events")
        .prefix_with("MATERIALIZED")
    )


@dataclass(frozen=True)
class LedgerCell:
    """A normalized cell's exact identity as a ledger output names it."""

    model: ColumnElement[str] | str
    key: ColumnElement[str]
    row: ColumnElement

    @classmethod
    def of(cls, table: Table) -> "LedgerCell":
        return cls(table.name, table.c.google_data_point_id, table.c.id)


def _cell_match(cell: LedgerCell, output: FromClause):
    return and_(
        output.c.kind == cell.model,
        output.c.normalized_key == cell.key,
        output.c.row_id == cell.row,
    )


def retained_output_claim(table: Table | LedgerCell, bindings: ArchiveBindings):
    cell = LedgerCell.of(table) if isinstance(table, Table) else table
    claims = []
    m = PluginLegacyArchive.__table__.c
    for spec in bindings.retained:
        output = spec.outputs
        if output is not None:
            relation, filters = _retained_parts(spec)
            claim = (
                select(output.c.row_id)
                .select_from(
                    output.join(
                        relation,
                        m.canonical_record_id == output.c.record_id,
                    )
                )
                .where(
                    _cell_match(cell, output),
                    *filters,
                    spec.rows.c[spec.pk].is_not(None),
                )
            )
            claims.append((claim.correlate(table) if isinstance(table, Table) else claim).exists())
    return or_(literal(False), *claims)


def _linked_outputs(versions: FromClause, bindings: ArchiveBindings):
    version = versions.c
    native = PluginProjectionOutput.__table__
    linked = native.join(
        versions,
        and_(
            native.c.plugin_id == version.plugin_id,
            native.c.channel == version.channel,
            native.c.raw_kind == version.raw_kind,
            native.c.source_key == version.source_key,
            native.c.record_id == version.reference,
        ),
    )
    yield native, linked
    for spec in bindings.retained:
        output = spec.outputs
        if output is not None:
            retained = output.join(
                versions,
                and_(
                    version.legacy,
                    version.plugin_id == spec.binding.plugin_id,
                    version.reference == output.c.record_id,
                ),
            )
            yield output, retained


type PluginTarget = tuple[Literal["native", "legacy"], str]


def _plugin_archive_replay(
    db: PostgreSQL, bindings: ArchiveBindings, target: PluginTarget | None = None
):
    core, retained = [], []
    for spec in bindings.retained:
        versions = _retained_versions(db, spec, bindings)
        (core if spec.table_name in _CORE_TABLES else retained).append(versions)
    versions, winners = archive_replay_metadata(
        tuple(retained),
        _selector_scope(bindings.public_kind),
        target=target,
        events=lambda versions: db.archive_attach_events(
            versions,
            _effective_events(db, versions),
            ("plugin_id", "raw_kind", "channel", "source_key", "content_hash"),
        ),
    )
    return core, versions, winners


type PluginMembership = Literal["candidates", "owners", "labels"]


def _quarantined_identities(versions: FromClause, bindings: ArchiveBindings) -> FromClause:
    """Identities with a verified version whose ledger output names a quarantined cell.

    The same rule the owner dispositions apply to plugin records, stated without them, so
    label discovery can run before the owner relation exists. Each output probes its own
    table by primary key."""
    version = versions.c

    def quarantined(output: FromClause):
        return or_(
            *(
                and_(
                    output.c.kind == name,
                    select(table.c.id)
                    .where(
                        table.c.id == output.c.row_id,
                        table.c.google_data_point_id == output.c.normalized_key,
                        table.c.is_quarantined.is_(True),
                    )
                    .correlate(output)
                    .exists(),
                )
                for name in sorted(NORMALIZED_TABLES)
                if (table := Base.metadata.tables[name]) is not None
            )
        )

    arms = [
        select(*(version[name] for name in _IDENTITY))
        .select_from(linked)
        .where(version.verified, quarantined(output))
        for output, linked in _linked_outputs(versions, bindings)
    ]
    return (arms[0] if len(arms) == 1 else union_all(*arms)).subquery("p11_plugin_withheld")


def plugin_archive_members(
    session: AsyncSession,
    bindings: ArchiveBindings,
    *,
    membership: PluginMembership,
    ownership: FromClause | None = None,
    replay: tuple | None = None,
    target: PluginTarget | None = None,
):
    """Current verified plugin winners.

    ``candidates`` enumerates the read's candidates before ownership exists (seed building
    only). ``owners`` consumes a prepared owner relation: ``None`` is a certified empty one.
    ``labels`` lists eligible winners for label discovery, before any code exists, applying
    the plugin quarantine rule directly. There is no implicit unprepared mode."""
    if membership not in ("candidates", "owners", "labels"):
        raise ValueError("Unprepared plugin archive membership")
    db = database(session)
    core, versions, winners = (
        replay
        if replay is not None and target is None
        else _plugin_archive_replay(db, bindings, target)
    )
    c = winners.c
    observation = PluginObservation.__table__
    shadow = _core_shadow(core, winners)
    quarantine: ColumnElement[bool] = literal(False)
    if membership == "owners" and ownership is not None:
        c_owner = ownership.c
        store = case((c.legacy, "plugin-legacy"), else_="plugin-native")
        # Owner IDs and a listed winner's ID are both validated lowercase UUID text: one
        # uncorrelated set test, not a scan of the owners for every winner.
        quarantine = tuple_(store, c.id).in_(
            select(c_owner.provider, c_owner.raw_id).where(
                c_owner.provider.in_(("plugin-legacy", "plugin-native")),
                c_owner.raw_id.is_not(None),
            )
        )
    elif membership == "labels":
        withheld = _quarantined_identities(versions, bindings)
        quarantine = tuple_(*(c[name] for name in _IDENTITY)).in_(select(withheld))
    selection = select(
        case((c.id.regexp_match(_UUID), db.archive_uuid(c.id))).label("id"),
        c.raw_kind,
        c.channel,
    )
    coded: ColumnElement[bool] = literal(True)
    if membership != "labels":
        kind = bindings.codes.code(db, "kind", c.raw_kind)
        channel = bindings.codes.code(db, "channel", c.channel)
        # Candidates are enumerated whole; an owner read lists only rows with a code, and the
        # bound map holds the labels of every eligible record.
        if membership == "owners":
            coded = and_(kind.is_not(None), channel.is_not(None))
        # The code also names the winner's identifier, its outer-joined observation and its
        # installed plugin (NULLIF of a value with itself is NULL). A condition on it, such
        # as a requested kind, can then run only above the ranking and both joins: the work
        # done for a kind never depends on its superseded versions or on its records
        # withheld as deleted at the source.
        barrier = (cast(c.id, String), observation.c.id, InstalledPlugin.id)
        code = func.coalesce(kind, *(func.nullif(value, value) for value in barrier))
        selection = select(
            case((c.id.regexp_match(_UUID), db.archive_uuid(c.id))).label("id"),
            code.label("data_type"),
            c.source_start_time,
            c.source_end_time,
            c.source_timezone,
            c.content_hash.label("payload_hash"),
            c.plugin_id,
            channel.label("plugin_channel"),
            case((c.legacy, "legacy"), else_="native").label("plugin_store"),
            c.reference.label("plugin_reference"),
            c.legacy_table,
            c.raw_kind,
            c.channel,
            c.source_key,
            literal("plugin_health_fields_only/1").label("policy_revision"),
            _quantity_schema(bindings, c).label("quantity_schema"),
            observation.c.id.label("event_revision"),
        )
    return (
        selection.select_from(winners)
        .outerjoin(observation, observation.c.id == c.event_id)
        .join(InstalledPlugin, InstalledPlugin.id == c.plugin_id)
        .where(
            c.verified,
            c.id.regexp_match(_UUID),
            c.content_hash.regexp_match(_HASH),
            c.plugin_id.regexp_match("^" + PLUGIN_ID.pattern + "$"),
            or_(observation.c.id.is_(None), observation.c.event == "source_returned"),
            ~shadow,
            ~quarantine,
            coded,
        )
        .subquery("p11_plugin_members")
    )


def plugin_archive_labels(session: AsyncSession, bindings: ArchiveBindings) -> CompoundSelect:
    """Distinct raw kinds and, separately, distinct raw channels of eligible plugin records.

    Independent of the requested kind: every read of a snapshot discovers the same labels."""
    members = plugin_archive_members(
        session, replace(bindings, public_kind=None), membership="labels"
    ).c
    return union_all(
        select(literal("kind").label("domain"), members.raw_kind.label("label")).distinct(),
        select(literal("channel"), members.channel).distinct(),
    )


def plugin_archive_candidate_cells(
    session: AsyncSession,
    bindings: ArchiveBindings,
    filters: Callable[[FromClause], tuple[ColumnElement[bool], ...]],
):
    db = database(session)
    replay = _plugin_archive_replay(db, bindings)
    _, versions, winners = replay
    members = plugin_archive_members(session, bindings, membership="candidates", replay=replay)
    # Each candidate member carries its winner's identity and store, so the ledger rows join
    # the candidates on plain identity columns; no statement joins the winners to themselves.
    m = members.c
    chosen = (
        select(
            *(m[name] for name in _IDENTITY),
            db.archive_uuid_text(m.id).label("id"),
            (m.plugin_store == "legacy").label("legacy"),
        )
        .where(*filters(members))
        .cte("archive_plugin_candidate_winners")
        .prefix_with("MATERIALIZED")
    )
    version, w = versions.c, chosen.c
    claims = []
    for output, linked in _linked_outputs(versions, bindings):
        c = output.c
        claims.append(
            select(
                db.archive_uuid_text(c.row_id).label("id"),
                c.kind.label("model"),
                c.normalized_key.label("physical_key"),
                w.id.label("raw_id"),
                case((w.legacy, "plugin-legacy"), else_="plugin-native").label("provider"),
            )
            .select_from(linked)
            .join(chosen, _identity(version, w))
            .where(version.verified)
        )
    statement = claims[0] if len(claims) == 1 else union_all(*claims)
    return statement.cte("archive_plugin_cell_candidates").prefix_with("MATERIALIZED"), replay


def _core_shadow(core: list[Select], winners: FromClause):
    matches = []
    for statement in core:
        adopted = statement.subquery()
        matches.append(
            select(adopted.c.id)
            .where(
                _identity(adopted.c, winners.c, version=True),
                adopted.c.verified,
            )
            .correlate(winners)
            .exists()
        )
    return or_(literal(False), *matches)


def _plugin_body_sources(
    bindings: ArchiveBindings, eligible: FromClause, store: str, legacy_table: str | None
):
    e = eligible.c
    if store == "native":
        p = PluginRecord.__table__.c
        return [
            select(cast(p.body, Text).label("body")).select_from(
                eligible.join(PluginRecord, p.id == e.plugin_reference)
            )
        ]
    sources = []
    m = PluginLegacyArchive.__table__.c
    for spec in bindings.retained:
        if spec.table_name in _CORE_TABLES or spec.table_name != legacy_table:
            continue
        old = spec.rows.c
        joined, filters = _retained_parts(spec)
        sources.append(
            select(cast(old.body, Text).label("body"))
            .select_from(eligible.join(joined, m.canonical_record_id == e.plugin_reference))
            .where(*filters)
        )
    return sources


def plugin_archive_body(
    session: AsyncSession,
    bindings: ArchiveBindings,
    selection: Select,
    store: str,
    legacy_table: str | None,
):
    db = database(session)
    eligible = selection.cte("p11_admitted_plugin")
    e = eligible.c
    absent = db.archive_json_null()
    body = (
        _plugin_body_sources(bindings, eligible, store, legacy_table) if bindings.quantities else []
    )
    if not body:
        return select(absent.label("raw_json"), literal(True).label("plugin_quantity")).select_from(
            eligible
        )
    stored = (body[0] if len(body) == 1 else union_all(*body)).scalar_subquery()
    return select(
        case((e.quantity_schema, db.archive_plugin_quantity(stored)), else_=absent).label(
            "raw_json"
        ),
        literal(True).label("plugin_quantity"),
    ).select_from(eligible)
