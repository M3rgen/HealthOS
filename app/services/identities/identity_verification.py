"""Verify identity aliases, supersessions, source chains and archive integrity."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex

from app.core.jsonb import readable, stored_body
from app.core.timeutil import as_utc
from app.db.base import Base
from app.db.dialect import database, database_operation
from app.db.guards import definitions
from app.models.eligibility import raw_counted
from app.models.identity_constants import DECIDERS
from app.models.identity_queries import in_force_sql
from app.models.identity_tables import (
    IdentityReconcileState,
    RawHealthDataIdentity,
    RawSourceChain,
    RawSourceDecision,
    RawSourceDevice,
)
from app.models.state import RawHealthData
from app.parsers.identity import reading, record_identity

from .identity_backfill_agreement import summed_agreement
from .identity_backfill_reading import spec_for
from .identity_schema import identity_tables_missing, verify_identity_schema
from .identity_verification_links import verify_supersessions
from .source_chain_evidence import owner_decision_of, parse_agreement, parse_evidence
from .source_chain_model import Chains
from .source_chain_repository import load_chains

# Compare every alias and both ends of every link against one projection of the raw table.
# Keep the body comparison separate so no JSON goes through this join. Only bad keys and
# live ends of in-force links need to survive it. The raw id PK and both link FKs give one
# comparison per end. The link PK (old_raw_id, new_raw_id) gives one error per bad link,
# even if both ends disagree, without merging different links of the same old row.
_RAW_KEYS_SQL = text(
    f"""
    WITH expected AS (
        SELECT a.raw_id, a.data_type, a.google_data_point_id, a.identity_key,
               NULL AS old_raw_id, NULL AS new_raw_id, false AS holder, false AS active
        FROM raw_health_data_identity a
        UNION ALL
        SELECT CASE WHEN side.holder THEN s.new_raw_id ELSE s.old_raw_id END, s.data_type,
               CASE WHEN side.holder THEN s.new_google_data_point_id
                    ELSE s.old_google_data_point_id END,
               NULL, s.old_raw_id, s.new_raw_id, side.holder, {in_force_sql("s")}
        FROM raw_health_data_supersessions s
        CROSS JOIN (SELECT false AS holder UNION ALL SELECT true) side
    ), compared AS (
        SELECT e.old_raw_id, e.new_raw_id, e.holder, e.identity_key,
               CASE WHEN e.identity_key IS NOT NULL THEN e.data_type END AS alias_type,
               r.data_type <> e.data_type OR r.google_data_point_id <> e.google_data_point_id
                   AS mismatch,
               e.active AND r.source_deleted_at IS NULL AS live
        FROM expected e JOIN raw_health_data r ON r.id = e.raw_id
    ), checked AS MATERIALIZED (
        SELECT * FROM compared WHERE mismatch OR live
    )
    SELECT alias_type, identity_key, old_raw_id, 0 AS counted_again
    FROM checked WHERE identity_key IS NOT NULL
    UNION ALL
    SELECT NULL, NULL, old_raw_id, 0 FROM checked
    WHERE old_raw_id IS NOT NULL AND mismatch
    GROUP BY old_raw_id, new_raw_id
    UNION ALL
    SELECT NULL, NULL, NULL, count(*) FROM (
        -- Live rows superseded only by links in force whose holders are all marked deleted:
        -- readers count them again. A group here holds live ends of links in force, so one
        -- without a live holder has a live old row.
        SELECT old_raw_id FROM checked WHERE live
        GROUP BY old_raw_id HAVING count(*) FILTER (WHERE holder) = 0
    ) counted
    """
)
# Every cycle of links, of any state (a cycle in force would hide all its rows).
_LINK_CYCLE_SQL = text(
    "WITH RECURSIVE walk(start_id, current_id, depth) AS ("
    " SELECT old_raw_id, new_raw_id, 1 FROM raw_health_data_supersessions"
    " UNION"
    " SELECT w.start_id, s.new_raw_id, w.depth + 1 FROM walk w"
    " JOIN raw_health_data_supersessions s ON s.old_raw_id = w.current_id"
    " WHERE w.depth < 64 AND w.current_id <> w.start_id)"
    " SELECT DISTINCT start_id FROM walk WHERE current_id = start_id"
)
# Every identity-merged event (raw_health_data_events, guarded by 0011) has its link: a
# supersession table that was emptied or swapped for an empty copy shows up here.
_MERGED_WITHOUT_LINK_SQL = text(
    "SELECT e.raw_id FROM raw_health_data_events e WHERE e.event = 'identity-merged' "
    "AND NOT EXISTS (SELECT 1 FROM raw_health_data_supersessions s WHERE s.old_raw_id = e.raw_id)"
)


@dataclass
class _ChainRow:
    old: str
    new: str
    decided_by: str
    evidence: str
    created_at: datetime


async def _chain_rows(session: AsyncSession) -> dict[str, list[_ChainRow]]:
    found: dict[str, list[_ChainRow]] = defaultdict(list)
    rows = await session.execute(
        select(
            RawSourceChain.data_type,
            RawSourceChain.from_fingerprint,
            RawSourceChain.to_fingerprint,
            RawSourceChain.decided_by,
            RawSourceChain.evidence,
            RawSourceChain.created_at,
        ).order_by(RawSourceChain.id)
    )
    for data_type, old, new, decided_by, evidence, created in rows:
        found[data_type].append(_ChainRow(old, new, decided_by, evidence, as_utc(created)))
    return found


async def _decision_rows(session: AsyncSession) -> dict[int, tuple]:
    rows = await session.execute(
        select(
            RawSourceDecision.id,
            RawSourceDecision.data_type,
            RawSourceDecision.decision,
            RawSourceDecision.first_fingerprint,
            RawSourceDecision.second_fingerprint,
        )
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def verify_identities(session: AsyncSession) -> tuple[int, list[str], list[str]]:
    """Aliases, supersession links, source chains, devices and decisions are consistent.

    Returns (aliases, errors, notes). Besides the key checks: no links form a cycle (in any
    state), no link supersedes a record that carries its own Google id (but a row of a hollow
    name, by the row of its own record: app/services/identities/hollow_names.py), every link joins
    two
    rows of one v2 key, and its two recorded fingerprints - and the rows' forms now - are one
    or were joined by recorded chain links (at any time: a later link may have given the
    holder a newer form); every identity-merged event still has its link. Every chain was
    decided by the reconciler on evidence that satisfies the rule (or by the owner, with the
    decision row), both its fingerprints have sightings, and those never narrowed since (they
    only widen); the live chains never fork or cycle; and ``raw_source_devices`` - what
    readers count by - says for every fingerprint the device its live chains make. Notes, not
    errors: chains rejected or refuted (their links no longer hide anything), links no longer
    in force, live superseded rows whose holders were marked deleted (readers count them
    again), and rows whose holder is itself superseded.
    """
    notes: list[str] = []
    missing = await identity_tables_missing(session)
    if missing:
        return 0, await _missing_tables_error(session, missing), notes
    _, _, triggers = definitions()
    guarded = {table for table, _, _ in triggers}
    errors: list[str] = await verify_identity_schema(session, guarded)
    count = await session.scalar(select(func.count()).select_from(RawHealthDataIdentity)) or 0
    await _verify_raw_links(session, errors, notes)
    recorded = await _chain_rows(session)
    decisions = await _decision_rows(session)
    chains: dict[str, Chains] = {}
    for data_type in sorted(
        {*recorded, *(row[0] for row in decisions.values()), *await _device_types(session)}
    ):
        chains[data_type] = await load_chains(session, data_type)
    link_errors, link_notes = await verify_supersessions(session, chains, spec_for)
    errors.extend(link_errors)
    notes.extend(link_notes)
    _verify_devices(chains, errors, notes)
    for data_type, rows in sorted(recorded.items()):
        for row in rows:
            _verify_recorded_chain(data_type, row, chains[data_type], decisions, errors, notes)
    _verify_owner_decisions(decisions, chains, errors)
    notes.extend(await _duplicate_notes(session, chains))
    errors.extend(await _verify_agreement(session))
    notes.extend(await _index_notes(session))
    return count, errors, notes


async def _missing_tables_error(session: AsyncSession, missing: list[str]) -> list[str]:
    revision = None
    try:
        async with session.begin_nested():
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    except Exception:  # noqa: BLE001 - the revision is only for the message
        revision = None
    return [
        f"the database is at revision {revision or 'unknown'}, without the record "
        f"identity tables of 20261021_0012 ({', '.join(missing)}): run `alembic upgrade "
        "head` (docs/RUNBOOK.md, 20261021_0012) before verifying with this version"
    ]


async def _verify_raw_links(session: AsyncSession, errors: list[str], notes: list[str]) -> None:
    for data_type, key, raw_id, counted_again in await session.execute(_RAW_KEYS_SQL):
        if key is not None:
            errors.append(f"identity alias {data_type}/{key} does not match its raw row")
        elif raw_id is not None:
            errors.append(f"supersession of raw row {raw_id} does not match its rows")
        elif counted_again:
            notes.append(
                f"{counted_again} superseded row(s) count again: every row that held each was "
                "marked deleted at the source while the row itself is live"
            )
    for (raw_id,) in await session.execute(_LINK_CYCLE_SQL):
        errors.append(f"supersession of raw row {raw_id} forms a cycle")
    for (raw_id,) in await session.execute(_MERGED_WITHOUT_LINK_SQL):
        errors.append(
            f"raw row {raw_id} has an identity-merged event but no supersession link "
            "(the supersession table lost rows or was replaced)"
        )
    errors.extend(await _foreign_history(session))


def _verify_devices(chains: dict[str, Chains], errors: list[str], notes: list[str]) -> None:
    for data_type, current in sorted(chains.items()):
        conflicting = current.conflicting_devices()
        if conflicting:
            one, other = conflicting[0]
            # A note, never an error: links are append-only, so an error could never be cleared.
            notes.append(
                f"source chains of {data_type}: {len(conflicting)} pair(s) of sources with two "
                f"values of a device field are one device (e.g. {one[:12]} and {other[:12]}): "
                "no supersession joins their rows; reject the chain that joined the wrong form "
                "(identity-sources lists them)"
            )
        for problem in current.problems():
            errors.append(f"source chains of {data_type}: {problem} (a chain never forks)")
        wrong = current.devices_to_log()
        if wrong:
            errors.append(
                f"raw_source_devices of {data_type} does not match its live chains for "
                f"{len(wrong)} source(s) (e.g. {sorted(wrong)[0][:12]}): readers would count "
                "supersessions wrongly"
            )


def _verify_recorded_chain(
    data_type: str,
    row: _ChainRow,
    current: Chains,
    decisions: dict[int, tuple],
    errors: list[str],
    notes: list[str],
) -> None:
    name = f"source chain of {data_type} {row.old[:12]} -> {row.new[:12]}"
    if row.decided_by not in DECIDERS:
        errors.append(f"{name} was not decided by the reconciler ({row.decided_by!r})")
    owner = row.decided_by == "owner"
    decided = parse_evidence(row.evidence, owner=owner)
    if decided is None:
        errors.append(f"{name} has no evidence that satisfies the chain rule")
    if owner:
        decision = decisions.get(owner_decision_of(row.evidence) or -1)
        if decision != (data_type, "link", row.old, row.new):
            errors.append(f"{name} names no owner decision to link them")
    before, after = current.spans.get(row.old), current.spans.get(row.new)
    if before is None or after is None:
        errors.append(f"{name} has no sightings for both sources (they were removed)")
        return
    name = f"source chain of {data_type} {before.label!r} -> {after.label!r}"
    if decided is not None and (
        before.first > decided[0].first
        or before.last < decided[0].last
        or after.first > decided[1].first
        or after.last < decided[1].last
    ):
        errors.append(f"{name}: the sightings narrowed since it was decided")
    if current.rejected(row.old, row.new):
        notes.append(
            f"{name} was rejected by the owner: it is no longer used, and the rows it "
            "linked count on their own unless another chain joins their sources"
        )
    elif current.refuted(row.old, row.new):
        notes.append(
            f"{name} is refuted (two devices: different values for one record, or the "
            "owner's decision): it is no longer used, and the rows it linked count on "
            "their own"
        )


def _verify_owner_decisions(
    decisions: dict[int, tuple], chains: dict[str, Chains], errors: list[str]
) -> None:
    for decision_id, (data_type, _, first, second) in sorted(decisions.items()):
        spans = chains[data_type].spans
        if first not in spans or second not in spans:
            errors.append(
                f"owner decision {decision_id} of {data_type} names a source without sightings"
            )


async def _duplicate_notes(session: AsyncSession, chains: dict[str, Chains]) -> list[str]:
    notes: list[str] = []
    for data_type, (doubled, by_one) in sorted((await _counted_twice(session, chains)).items()):
        if doubled:
            notes.append(
                f"{doubled} record(s) of {data_type} are counted more than once within one "
                "device (rows of one key and reading that no link in force joins yet): the next "
                "identity-backfill links them, unless they are listed under conflicts"
            )
        if by_one:
            notes.append(
                f"{by_one} record(s) of {data_type} have more than one counted row of one source "
                "(an older value counted beside the one returned last, which a reading of its "
                "own kept visible): the next complete fetch of their window marks the one no "
                "longer returned"
            )
    return notes


_BUILD_DELETED_INDEX = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_raw_health_data_source_deleted ON "
    "raw_health_data (data_type, google_data_point_id) WHERE source_deleted_at IS NOT NULL"
)


@database_operation
async def _index_notes(session: AsyncSession) -> list[str]:
    """The partial index of 0012 missing, and every invalid index on raw_health_data (an
    interrupted concurrent build or rebuild, ``..._ccnew``), each with its statement."""
    notes = []
    valid = (await session.execute(_DELETED_INDEX_SQL)).scalar_one_or_none()
    if valid is None:
        notes.append(
            "index ix_raw_health_data_source_deleted is missing (the analytics views are slower "
            f"without it): build it with {_BUILD_DELETED_INDEX} when no dump or long "
            "transaction runs (docs/RUNBOOK.md)"
        )
    notes.extend(await _reader_index_notes(session))
    for (name,) in await session.execute(_INVALID_INDEXES_SQL):
        if name in READER_INDEXES:
            continue  # named above, with its own statements
        if name == "ix_raw_health_data_source_deleted":
            notes.append(
                f"index {name} is invalid (an interrupted concurrent build; it is not used): "
                f"rebuild it with REINDEX INDEX CONCURRENTLY {name} when no dump or long "
                "transaction runs (docs/RUNBOOK.md)"
            )
        else:
            notes.append(
                f"index {name} on raw_health_data is invalid (left by an interrupted concurrent "
                "build or REINDEX; it holds no data of its own and is not used, but writers "
                f"keep it up to date): DROP INDEX CONCURRENTLY {name} removes it, or REINDEX "
                f"INDEX CONCURRENTLY {name} rebuilds it (docs/RUNBOOK.md)"
            )
    return notes


# The partial indexes of migration 20261116_0041. An upgrade leaves one for later while a
# client session holds a transaction open, and an interrupted build leaves it invalid.
READER_INDEXES = (
    "ix_raw_health_data_long_steps",
    "ix_steps_provider_record",
    "ix_heart_rate_variability_provider_record",
    "ix_oxygen_saturation_provider_record",
    "ix_raw_health_data_supersessions_type_keys",
    "ix_heart_rate_provider_time",
)


def reader_index_statement(name: str) -> str:
    """The statement that builds the reader index ``name``, from its model."""
    (index,) = [
        index
        for table in Base.metadata.tables.values()
        for index in table.indexes
        if index.name == name
    ]
    ddl = str(CreateIndex(index, if_not_exists=True).compile(dialect=postgresql.dialect()))
    return " ".join(ddl.replace("CREATE INDEX", "CREATE INDEX CONCURRENTLY", 1).split()) + ";"


async def _reader_index_notes(session: AsyncSession) -> list[str]:
    """Each reader index missing or invalid, with the statements that build it."""
    valid = dict((await session.execute(_READER_INDEXES_SQL)).all())
    notes = []
    for name in READER_INDEXES:
        if valid.get(name) is True:
            continue
        state = "is missing" if name not in valid else "is invalid (an interrupted build)"
        notes.append(
            f"index {name} of 20261116_0041 {state}; the history views are slower without it. "
            "When no dump or long transaction runs, run each statement on its own: "
            f"DROP INDEX CONCURRENTLY IF EXISTS {name}; then {reader_index_statement(name)} "
            "(docs/MIGRATIONS.md)"
        )
    if not await session.scalar(_LONG_STEP_STATISTICS_SQL):
        # The long-step expression is the long steps' index predicate (LONG_STEP_SQL).
        table = Base.metadata.tables["raw_health_data"]
        (index,) = [i for i in table.indexes if i.name == READER_INDEXES[0]]
        expression = index.dialect_options["postgresql"]["where"]
        notes.append(
            "statistics raw_health_data_long_steps of 20261116_0041 are missing; without them "
            "the planner may scan the raw and step tables for a past step window. Run: "
            f"CREATE STATISTICS IF NOT EXISTS raw_health_data_long_steps ON (({expression})) "
            "FROM raw_health_data; then ANALYZE raw_health_data (docs/MIGRATIONS.md)"
        )
    return notes


async def _verify_agreement(session: AsyncSession) -> list[str]:
    """The agreement counts per pair (identity_reconcile_state.pair_agreement, which decide
    whether a pair is taken for two devices) are the latest rows of raw_source_agreements
    summed."""
    summed = await summed_agreement(session)
    stored = {
        state.data_type: parse_agreement(state.pair_agreement)
        for state in (await session.scalars(select(IdentityReconcileState))).all()
    }
    errors = []
    for data_type in sorted(set(summed) | set(stored)):
        expected = summed.get(data_type, {})
        actual = {
            pair: (agree, disagree)
            for pair, (agree, disagree, _) in stored.get(data_type, {}).items()
            if agree or disagree
        }
        if expected != actual:
            errors.append(
                f"the agreement counts of {data_type} (identity_reconcile_state.pair_agreement) "
                "are not the sum of raw_source_agreements: they decide whether two sources are "
                "taken for two devices; run identity-backfill (a full run) to count them again"
            )
    return errors


@database_operation
async def _foreign_history(session: AsyncSession) -> list[str]:
    """A row without a Google id holds the payloads of one source only: a payload written onto
    another source's row would hide one source's history in another's."""
    found: dict[str, list[uuid.UUID]] = defaultdict(list)
    for data_type, raw_id in await session.execute(_FOREIGN_HISTORY_SQL):
        found[data_type].append(raw_id)
    return [
        f"{len(set(raw_ids))} raw row(s) of {data_type} hold payloads of more than one source "
        f"in their history (e.g. {sorted(set(raw_ids), key=str)[0]}): one source's payload "
        "was written onto another source's row"
        for data_type, raw_ids in sorted(found.items())
    ]


async def _counted_twice(
    session: AsyncSession, chains: dict[str, Chains]
) -> dict[str, tuple[int, int]]:
    """Per data type, the records counted more than once within one device - rows of one key,
    one device (as the live chains make it) and one reading that readers all count - and
    the records with more than one counted row of one fingerprint (two values of one source
    at one instant: one of them is no longer returned)."""
    raw = RawHealthData
    key = (raw.data_type, raw.source_start_time)
    # Eligibility is tested once, over the whole table (PostgreSQL then reads each table it
    # probes once); only the id and the group key go through the window's sort.
    counted = (
        select(raw.id, *key, func.count().over(partition_by=key).label("copies"))
        .where(raw_counted(), raw.source_start_time.is_not(None))
        .subquery()
    )
    start = (counted.c.data_type, counted.c.source_start_time)
    # The stored text, read once the strict way: a body no writer produced is the payload
    # check's mismatch already and is left out here instead of failing a second reading.
    query = (
        select(*start, database(session).retained_text(raw.raw_json))
        .select_from(counted)
        .join(raw, raw.id == counted.c.id)
        .where(counted.c.copies > 1)
        .order_by(*start)
    )
    doubled: Counter = Counter()
    twice_by_one: Counter = Counter()
    group: Counter = Counter()
    by_source: Counter = Counter()
    current: tuple | None = None

    def close() -> None:
        if current is not None:
            doubled[current[0]] += sum(1 for count in group.values() if count > 1)
            twice_by_one[current[0]] += sum(1 for count in by_source.values() if count > 1)

    result = await session.stream(query.execution_options(yield_per=5_000))
    async for data_type, start, stored in result:
        if (data_type, start) != current:
            close()
            current, group, by_source = (data_type, start), Counter(), Counter()
        if not readable(raw_json := stored_body(stored)):
            continue
        spec = spec_for(data_type)
        identity = record_identity(spec, raw_json)
        if identity is None:
            continue
        device = (chains.get(data_type) or Chains()).device(identity.source)
        group[(identity.match, device, reading(spec, raw_json))] += 1
        by_source[(identity.key, identity.source)] += 1
    close()
    return {
        data_type: (doubled[data_type], twice_by_one[data_type])
        for data_type in set(doubled) | set(twice_by_one)
        if doubled[data_type] or twice_by_one[data_type]
    }


async def _device_types(session: AsyncSession) -> list[str]:
    return list((await session.scalars(select(RawSourceDevice.data_type).distinct())).all())


# Rows whose earlier payloads came from another source than the current one (PostgreSQL;
# records with their own Google id may change source, every other row never does).
_FOREIGN_HISTORY_SQL = text(
    "SELECT DISTINCT r.data_type, r.id FROM raw_health_data_versions v "
    "JOIN raw_health_data r ON r.id = v.raw_id "
    "WHERE NOT (r.raw_json ? 'name' OR r.raw_json ? 'dataPointName' "
    "OR v.raw_json ? 'name' OR v.raw_json ? 'dataPointName') "
    # A missing dataSource and a JSON null one are the same source (one fingerprint).
    "AND COALESCE(v.raw_json -> 'dataSource', 'null'::jsonb) "
    "IS DISTINCT FROM COALESCE(r.raw_json -> 'dataSource', 'null'::jsonb)"
)
_INVALID_INDEXES_SQL = text(
    "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND i.indrelid = 'raw_health_data'::regclass "
    "AND NOT i.indisvalid ORDER BY c.relname"
)
_LONG_STEP_STATISTICS_SQL = text(
    "SELECT EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxname = 'raw_health_data_long_steps')"
)
_READER_INDEXES_SQL = text(
    "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = current_schema() "
    "AND c.relname IN ('ix_raw_health_data_long_steps', 'ix_steps_provider_record', "
    "'ix_heart_rate_variability_provider_record', 'ix_oxygen_saturation_provider_record', "
    "'ix_raw_health_data_supersessions_type_keys', 'ix_heart_rate_provider_time')"
)
_DELETED_INDEX_SQL = text(
    "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relname = 'ix_raw_health_data_source_deleted'"
)
