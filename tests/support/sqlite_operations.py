"""Database operations required only by synthetic SQLite tests.

Production operations remain PostgreSQL code. These alternatives are selected explicitly
by the adapter installed from conftest, never by application startup.
"""

import hashlib
import sqlite3
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager

from sqlalchemy import LargeBinary, cast, event, select, text

from app.core.jsonb import readable, stored_body
from app.db.metric_history import LOCK_TIMEOUT_MS
from app.models.raw_versions import RawApiResponse, RawHealthDataVersion
from app.models.state import RawHealthData
from app.parsers.identity import google_name, record_identity
from app.services.identities.identity_backfill_reading import spec_for
from app.services.readers.coverage_cells import CellsUnusable
from app.services.readers.measurement_windows import raw_interval_window
from app.services.readers.step_packets import PacketsUnusable
from support.sqlite_guards import SQLITE_TRIGGER_SQL
from support.sqlite_ownership import _SqliteLock


async def no_errors(*args, **kwargs):
    return []


async def no_lock(*args, **kwargs):
    pass


async def denied(*args, **kwargs):
    return False


async def granted(*args, **kwargs):
    return True


async def projection_write_lock(session):
    # Take SQLite's single writer lock before comparing raw versions.
    await session.execute(text("UPDATE plugin_projection_outputs SET row_id = row_id WHERE 0"))


async def no_rejections(*args, **kwargs):
    return set()


async def no_role_risk(*args, **kwargs):
    return None


async def no_step_packets(*args, **kwargs):
    # Step packets and their triggers exist on PostgreSQL only: reads stay raw.
    raise PacketsUnusable
    yield  # pragma: no cover - makes this an async generator, as the PostgreSQL reader


async def no_coverage_cells(*args, **kwargs):
    # Coverage cells and their triggers exist on PostgreSQL only: reads stay raw.
    raise CellsUnusable


@asynccontextmanager
async def run_lock(*args, **kwargs):
    yield


@asynccontextmanager
async def recovery_lock(*args, **kwargs):
    yield True


def utc_day_text(session, moment):
    """The test engine stores instants as UTC text: its first ten characters are the date
    (the 0063 index triggers compare the same prefix)."""
    from sqlalchemy import func

    return func.substr(moment, 1, 10)


async def verify_trigger_definitions(session):
    errors = []
    stored = {
        (table, trigger): sql
        for table, trigger, sql in (
            await session.execute(
                text("SELECT tbl_name, name, sql FROM sqlite_master WHERE type = 'trigger'")
            )
        )
    }
    for trigger, (table, sql) in SQLITE_TRIGGER_SQL.items():
        if (table, trigger) not in stored:
            errors.append(f"protective trigger missing: {table}.{trigger}")
        elif " ".join(stored[(table, trigger)].split()) != " ".join(sql.split()):
            errors.append(f"protective trigger {table}.{trigger} was redefined")
    return errors


async def response_body_mismatches(session):
    errors = []
    rows = await session.stream(
        select(RawApiResponse.id, RawApiResponse.body, RawApiResponse.body_sha256)
        .order_by(RawApiResponse.id)
        .execution_options(yield_per=200)
    )
    async for row_id, body, expected in rows:
        if hashlib.sha256(body).hexdigest() != expected:
            errors.append(f"stored Google response {row_id} no longer matches its SHA-256")
    rows = await session.execute(
        text("SELECT payload_hash, raw_body FROM webhook_events WHERE raw_body IS NOT NULL")
    )
    webhooks = [digest for digest, body in rows if hashlib.sha256(body).hexdigest() != digest]
    return errors, webhooks


async def foreign_history(session):
    found: dict[str, list[uuid.UUID]] = defaultdict(list)
    # The stored text, read once the strict way: a body no writer produced is already the
    # payload check's mismatch, and is not read again here (PostgreSQL's jsonb cannot hold one).
    result = await session.stream(
        select(
            RawHealthData.data_type,
            RawHealthData.id,
            cast(RawHealthData.raw_json, LargeBinary).label("current"),
            cast(RawHealthDataVersion.raw_json, LargeBinary).label("earlier"),
        ).join(RawHealthDataVersion, RawHealthDataVersion.raw_id == RawHealthData.id)
    )
    async for data_type, raw_id, current_text, earlier_text in result:
        current, earlier = stored_body(current_text), stored_body(earlier_text)
        if not (readable(current) and readable(earlier)):
            continue
        if google_name(current) or google_name(earlier):
            continue
        spec = spec_for(data_type)
        now, then = record_identity(spec, current), record_identity(spec, earlier)
        if now is not None and then is not None and now.source != then.source:
            found[data_type].append(raw_id)
    return [
        f"{len(set(raw_ids))} raw row(s) of {data_type} hold payloads of more than one source "
        f"in their history (e.g. {sorted(set(raw_ids), key=str)[0]}): one source's payload "
        "was written onto another source's row"
        for data_type, raw_ids in sorted(found.items())
    ]


def refuse_while_held(operations, table, schema, where, what):
    from app.db.downgrade_guard import _quoted, _refused

    if operations.migration_context.as_sql:
        return
    target = _quoted(operations, table, schema)
    condition = f" WHERE {where}" if where else ""
    bind = operations.get_bind()
    if bind.scalar(text(f"SELECT 1 FROM {target}{condition} LIMIT 1")) is not None:
        raise RuntimeError(_refused(what))


def one_step_window(session, raw, start, stop):
    """SQLite has no interval type: the step window stays one part (the same rows)."""
    return (raw_interval_window("steps", raw, start, stop),)


def _restore_history_timeout(dbapi_connection, record, state):
    # The session can return the physical connection from commit, rollback or close.
    previous = record.info.pop("metric_history_busy_timeout", None)
    if previous is not None and not state.terminate_only:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {previous}")
        finally:
            cursor.close()


async def open_history_write(session, _plugin_id, _owner_key):
    connection = await session.connection()
    pool = connection.engine.pool
    if not event.contains(pool, "reset", _restore_history_timeout):
        event.listen(pool, "reset", _restore_history_timeout)
    previous = (await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()
    connection.info.setdefault("metric_history_busy_timeout", previous)
    await connection.exec_driver_sql(f"PRAGMA busy_timeout = {LOCK_TIMEOUT_MS}")
    await connection.exec_driver_sql("BEGIN IMMEDIATE")


def retry_history_write(_session, exc):
    if exc.connection_invalidated:
        return False
    code = getattr(exc.orig, "sqlite_errorcode", None)
    return code is not None and (
        code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        or code in (sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY)
    )


OPERATIONS = {
    "app.db.metric_history.open_history_read": no_lock,
    "app.db.metric_history.open_history_write": open_history_write,
    "app.db.metric_history.retry_history_write": retry_history_write,
    "app.services.interpretation.google_daily_readers._step_window_parts": one_step_window,
    "app.services.readers.measurement_windows.step_window_parts": one_step_window,
    "app.services.providers.plugin_sources.check_projection_snapshot": projection_write_lock,
    "app.services.readers.coverage_cells.projected_cells": no_coverage_cells,
    "app.services.readers.coverage_maintenance.available": denied,
    "app.services.readers.heart_maintenance.fence": denied,
    "app.services.readers.heart_projection.packets": no_role_risk,
    "app.services.readers.step_maintenance.available": denied,
    "app.services.readers.step_maintenance.fence": denied,
    "app.services.readers.step_packets.packed_documents": no_step_packets,
    "app.db.ownership._run_lock": _SqliteLock,
    "app.db.downgrade_guard._refuse_while_held": refuse_while_held,
    "app.services.identities.source_chain_locks.lock_data_type": no_lock,
    "app.services.identities.source_chain_locks.try_lock_deferrals": granted,
    "app.services.identities.source_chain_locks.backfill_lock": run_lock,
    "app.services.identities.identity_schema.identity_tables_missing": no_errors,
    "app.services.identities.identity_schema.verify_identity_schema": no_errors,
    "app.db.role_check.database_role_risk": no_role_risk,
    "app.services.archive.civil_index_verification.utc_day_text": utc_day_text,
    # The test engine's extractor is a registered Python function, not a catalog object.
    "app.services.archive.raw_history_verification.civil_extractor_errors": no_errors,
    "app.services.archive.raw_history_verification.verify_trigger_definitions": (
        verify_trigger_definitions
    ),
    "app.services.archive.responses.response_body_mismatches": response_body_mismatches,
    "app.services.identities.identity_verification._index_notes": no_errors,
    "app.services.identities.identity_verification._foreign_history": foreign_history,
    "app.services.archive.raw_history_writing.jsonb_rejects": no_rejections,
    "app.services.interpretation.derived.build_fence": granted,
    "app.sync.watchdog.recovery_lock": recovery_lock,
    "app.services.archive.manual_flags._hold_flag_writer": no_lock,
    "app.services.archive.sleep_choices.hold_choice_writer": no_lock,
    "app.services.archive.manual_flags._date_after": no_lock,
}
