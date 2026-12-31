"""Verify raw version integrity and the archive's protective triggers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jsonb import (
    MISMATCH,
    readable,
    refused_text,
    stored_body,
)
from app.db.dialect import database, database_operation
from app.db.guards import definitions
from app.models.raw_versions import RawHealthDataVersion
from app.models.retrieval import CHECKPOINT_TABLE, RECEIPT_TABLES
from app.parsers.common import payload_hash
from app.services.shared import restored_trigger_matches
from scripts.verify_package import respelled_digest_match

if TYPE_CHECKING:
    from .provider_verification import FamilyChecks

_CONTIGUITY_SQL = text(
    "SELECT raw_id, count(*), min(version), max(version) FROM raw_health_data_versions "
    "GROUP BY raw_id HAVING min(version) <> 1 OR max(version) <> count(*)"
)
_KEY_MISMATCH_SQL = text(
    "SELECT v.id FROM raw_health_data_versions v JOIN raw_health_data r ON r.id = v.raw_id "
    "WHERE v.data_type <> r.data_type OR v.google_data_point_id <> r.google_data_point_id"
)
_ORPHAN_SQL = text(
    "SELECT v.id FROM raw_health_data_versions v LEFT JOIN raw_health_data r "
    "ON r.id = v.raw_id WHERE r.id IS NULL"
)
_DUPLICATE_CURRENT_SQL = text(
    "SELECT data_type, google_data_point_id FROM raw_health_data "
    "GROUP BY data_type, google_data_point_id HAVING count(*) > 1"
)
# A version exists only because the payload changed: two neighbouring versions (the
# last one and the current row included) never carry the same payload and stored text.
_REPEAT_SQL = text(
    "SELECT raw_id, version FROM ("
    "  SELECT raw_id, version, payload_hash, body,"
    "         lag(payload_hash) OVER (PARTITION BY raw_id ORDER BY version) AS previous,"
    "         lag(body) OVER (PARTITION BY raw_id ORDER BY version) AS previous_body"
    "  FROM ("
    "    SELECT raw_id, version, payload_hash, CAST(raw_json AS TEXT) AS body"
    "    FROM raw_health_data_versions"
    "    UNION ALL"
    "    SELECT r.id, 2147483647, r.payload_hash, CAST(r.raw_json AS TEXT) FROM raw_health_data r"
    "    WHERE r.id IN (SELECT raw_id FROM raw_health_data_versions)"
    "  ) AS chain"
    ") AS neighbours WHERE payload_hash = previous AND body = previous_body"
)

_PG_TRIGGERS_SQL = text(
    "SELECT c.relname, t.tgname, t.tgenabled, p.proname, p.prosrc, pg_get_triggerdef(t.oid) "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid "
    "WHERE NOT t.tgisinternal AND n.nspname = current_schema()"
)
_STAND_IN_TRIGGERS_SQL = text(
    "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE NOT t.tgisinternal AND c.relnamespace = pg_my_temp_schema()"
)
_ENABLED = {"O": "enabled (not ALWAYS)", "D": "disabled", "R": "replica-only", "A": "always"}
_STAND_IN = "healthos_verify_"
# pg_get_triggerdef names the table schema-qualified right after the events.
_RELATION = re.compile(r" ON \S+ ")


def _canonical(definition: str, table: str) -> str:
    return " ".join(_RELATION.sub(f" ON {table} ", definition, count=1).split())


async def _expected_pg_definitions(session: AsyncSession) -> dict[tuple[str, str], str]:
    """What this server makes of each expected ``CREATE TRIGGER``, as pg_get_triggerdef.

    The statements are run against empty temporary copies of the guarded tables inside a
    savepoint that is rolled back, so the comparison uses the server's own deparsing (no
    hand-written expectation that a PostgreSQL release could spell differently).
    """
    expected: dict[tuple[str, str], str] = {}
    pg, _, triggers = definitions()
    # A database behind the code's head lacks the newer guarded tables and guard functions:
    # those triggers get no reference and are reported missing, instead of failing the whole
    # verification.
    tables = set(
        (
            await session.execute(
                text(
                    "SELECT name FROM unnest(CAST(:names AS text[])) name "
                    "WHERE to_regclass(quote_ident(name)) IS NOT NULL"
                ),
                {"names": sorted({table for table, _ in pg.values()})},
            )
        ).scalars()
    )
    calls = {trigger: function for _, trigger, function in triggers}
    present = set(
        (
            await session.execute(
                text("SELECT proname FROM pg_proc WHERE proname = ANY(:names)"),
                {"names": sorted(set(calls.values()))},
            )
        ).scalars()
    )
    savepoint = await session.begin_nested()
    try:
        for table in sorted(tables):
            await session.execute(text(f"CREATE TEMP TABLE {_STAND_IN}{table} (LIKE {table})"))
        for name, (table, sql) in pg.items():
            if table not in tables or calls.get(name, "") not in present:
                continue
            stand_in = sql.replace(f" ON {table} ", f" ON pg_temp.{_STAND_IN}{table} ", 1)
            await session.execute(text(stand_in))
        for relname, trigger, definition in await session.execute(_STAND_IN_TRIGGERS_SQL):
            table = relname.removeprefix(_STAND_IN)
            expected[(table, trigger)] = _canonical(definition, table)
    finally:
        await savepoint.rollback()
    return expected


async def verify_guards(session: AsyncSession) -> list[str]:
    """Every protective trigger exists, always fires, and is exactly the one created.

    A trigger that is missing, disabled (``ALTER TABLE ... DISABLE TRIGGER``), demoted to
    ordinary ``ENABLE`` (then ``session_replication_role = replica`` skips it), recreated
    with other events, timing or a narrower ``WHEN`` (``WHEN (false)``), or whose function
    was replaced would let a delete or overwrite through unnoticed. Any other trigger on a
    guarded table is reported too.
    """
    missing = await session.run_sync(
        lambda sync: [
            name
            for name in (*RECEIPT_TABLES, CHECKPOINT_TABLE)
            if not inspect(sync.connection()).has_table(name)
        ]
    )
    if missing:
        return [
            "retrieval evidence schema 20261025_0015 missing: "
            + ", ".join(missing)
            + "; run `alembic upgrade head` before verifying"
        ]
    return [*await verify_trigger_definitions(session), *await civil_extractor_errors(session)]


@database_operation
async def verify_trigger_definitions(session: AsyncSession) -> list[str]:
    errors: list[str] = []
    expected = await _expected_pg_definitions(session)
    found = {
        (table, trigger): (enabled, function, body, definition)
        for table, trigger, enabled, function, body, definition in (
            await session.execute(_PG_TRIGGERS_SQL)
        )
    }
    _, functions, triggers = definitions()
    guarded = {table for table, _, _ in triggers}
    for table, trigger, function in triggers:
        if (table, trigger) not in found:
            errors.append(f"protective trigger missing: {table}.{trigger}")
            continue
        enabled, actual_function, body, definition = found[(table, trigger)]
        if isinstance(enabled, bytes):
            enabled = enabled.decode()
        if enabled != "A":
            errors.append(
                f"protective trigger {table}.{trigger} is {_ENABLED.get(enabled, enabled)}; "
                f"run ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"
            )
        canonical = _canonical(definition, table)
        wanted = expected.get((table, trigger))
        if canonical != wanted and not (
            wanted and await restored_trigger_matches(session, table, trigger, wanted, canonical)
        ):
            errors.append(
                f"protective trigger {table}.{trigger} was redefined: {definition}; "
                f"expected {expected.get((table, trigger))}"
            )
        if actual_function != function:
            errors.append(f"protective trigger {table}.{trigger} calls {actual_function}()")
        elif body != functions[function]:
            errors.append(f"protective function {function}() was changed")
    known = {(table, trigger) for table, trigger, _ in triggers}
    known_functions = {function for _, _, function in triggers}
    for (table, trigger), (_, function, _, definition) in sorted(found.items()):
        if table in guarded and (table, trigger) not in known:
            errors.append(f"unexpected trigger on guarded table {table}: {definition}")
        elif table not in guarded and function in known_functions:
            # A guard on a table that is not guarded: a guarded table renamed away (and an
            # unguarded copy put in its place) keeps its triggers.
            errors.append(
                f"protective trigger {trigger} sits on {table}, which is not a guarded table "
                "(was a guarded table renamed or replaced?)"
            )
    return errors


@database_operation
async def civil_extractor_errors(session: AsyncSession) -> list[str]:
    """The extractor both index sync triggers call must be exactly the declared one.

    The triggers' own functions can be intact while the helper they call is not: a wrong
    extraction leaves the civil-day index without keys the readers rely on (0063).
    """
    from app.models import google_civil_days as civil

    declared = civil.EXTRACTOR
    rows = [
        # pg_proc's "char" columns arrive as bytes; proconfig as a list or None.
        tuple(value.decode() if isinstance(value, bytes) else value for value in row)
        for row in await session.execute(text(civil.EXTRACTOR_CATALOG), {"name": declared.name})
    ]
    prefix = f"damaged schema: civil-day extractor {declared.signature}"
    if not rows:
        return [f"{prefix} missing"]
    if len(rows) > 1:
        return [f"{prefix} not unique: {len(rows)} functions named {declared.name}"]
    expected = declared.catalog(civil.pg_civil_select())
    changed = [
        field
        for field, found, wanted in zip(civil.EXTRACTOR_FIELDS, rows[0], expected, strict=True)
        if (list(found) if isinstance(found, list) else found)
        != (list(wanted) if isinstance(wanted, tuple) else wanted)
    ]
    return [f"{prefix} changed: {', '.join(changed)}"] if changed else []


def counted_as_respelled(
    checks: FamilyChecks, respells: bool, payload: object, expected: str
) -> bool:
    """Count a raw payload whose digest differs if jsonb may have respelled it; else False.

    Only on a database that respells numbers (the rule of the archive witness check,
    app/services/umay/archive_evidence_verification.py). Reading a stored float zero as
    ``-0.0`` or a whole number as the float written with an exponent: if that reproduces the
    digest, the payload is the writer's (``respelled``); if it holds more such numbers than
    RESPELLING_POSITIONS, none is tried (``untried``). Neither is an error.
    """
    if not respells:
        return False
    # Serialized once and rehashed per alternative (payload_hash's canonical text).
    found = respelled_digest_match(payload, expected)
    if found is False:
        return False
    if found:
        checks.respelled += 1
    else:
        checks.untried += 1
    return True


def judge_payload(
    stored: str | None, expected: str, checks: FamilyChecks | None, respells: bool
) -> str | None:
    """VERIFIED, MISMATCH, HISTORICAL or READER for a stored raw payload; None if counted.

    The text is judged exactly (stored_body) before either hash check: text no writer produced,
    such as a number only rounding to the writer's double, is a mismatch (or historical text,
    refused_text) and is never respelled. With ``checks``, a parsed payload whose digest
    differs goes through counted_as_respelled (None).
    """
    return judge_body(stored, stored_body(stored), expected, checks, respells)


def judge_body(
    stored: str | bytes | None,
    payload: object,
    expected: str,
    checks: FamilyChecks | None,
    respells: bool,
) -> str | None:
    """judge_payload for a caller that already read ``payload = stored_body(stored)``."""
    if not readable(payload):
        return refused_text(stored, payload, expected)
    if payload_hash(payload) == expected:
        return VERIFIED
    if checks is not None and counted_as_respelled(checks, respells, payload, expected):
        return None
    return MISMATCH


VERIFIED = "verified"
# The error line for each refusal verdict, before the record's name.
REFUSAL_LINES = {
    "mismatch": "payload hash mismatch",
    "historical-text": "payload holds historical text this version refuses (U+0000)",
    "reader-limit": "payload nests deeper than this reader's limit",
}


async def verify_versions(
    session: AsyncSession, *, google: FamilyChecks | None = None
) -> tuple[int, list[str]]:
    """Check every history row; returns (rows checked, error messages).

    Each row is judged from its stored text (judge_payload). With ``google``, a row whose digest
    differs but which jsonb may have respelled is counted there (counted_as_respelled): neither
    checked nor an error.
    """
    errors: list[str] = []
    count = 0
    respells = google is not None and database(session).raw_json_respells_numbers
    versions = RawHealthDataVersion
    rows = await session.stream(
        select(
            versions.id,
            versions.data_type,
            versions.google_data_point_id,
            versions.version,
            database(session).retained_text(versions.raw_json),
            versions.payload_hash,
        ).execution_options(yield_per=1_000)
    )
    async for row_id, data_type, google_id, version, stored, expected in rows:
        if (verdict := judge_payload(stored, expected, google, respells)) is None:
            continue
        count += 1
        if verdict != VERIFIED:
            if google is not None:
                google.add(verdict)
            errors.append(
                f"version {REFUSAL_LINES[verdict]}: {data_type}/{google_id} "
                f"version {version} (history id {row_id})"
            )
    for raw_id, total, low, high in await session.execute(_CONTIGUITY_SQL):
        errors.append(
            f"version numbers not contiguous for raw row {raw_id}: "
            f"{total} history row(s) numbered {low}..{high}"
        )
    for (row_id,) in await session.execute(_KEY_MISMATCH_SQL):
        errors.append(f"history id {row_id} does not match its record's key")
    for (row_id,) in await session.execute(_ORPHAN_SQL):
        errors.append(f"history id {row_id} has no current row")
    for data_type, google_id in await session.execute(_DUPLICATE_CURRENT_SQL):
        errors.append(f"more than one current version: {data_type}/{google_id}")
    for raw_id, version in await session.execute(_REPEAT_SQL):
        label = "current version" if version == 2147483647 else f"version {version}"
        errors.append(f"{label} of raw row {raw_id} repeats the previous payload")
    return count, errors
