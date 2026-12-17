"""Append-only journal tables and downgrade refusal on migrated PostgreSQL."""

import asyncio
import logging
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from support.migration_chain import APPLE_PACKAGES, CONTEXT_JOURNAL, HEAD, READ_SOURCE_TABLES

from app.db.base import Base
from app.models.context_journal import ENTRIES, LABELS, TABLES, ContextJournalEntry
from app.services.archive import context_journal
from app.services.archive.raw_history_verification import verify_guards
from app.services.umay.codex_health import read_health

pytestmark = pytest.mark.integration

INSERT = {
    ENTRIES: text(
        f"INSERT INTO {ENTRIES} (id, kind, answer, event_at, event_precision, timezone, "
        "utc_offset_minutes) VALUES (gen_random_uuid(), 'caffeine', 'value', "
        "'2026-01-01T00:00:00Z', 'exact', 'UTC', 0)"
    ),
    LABELS: text(
        f"INSERT INTO {LABELS} (id, kind, name, name_key) "
        "VALUES (gen_random_uuid(), 'medication', 'fixture-label-qz7', "
        "convert_to('fixture-label-qz7', 'UTF8'))"
    ),
}
JOURNAL_TRIGGERS = text(
    "SELECT c.relname, t.tgname, t.tgenabled::text AS tgenabled, t.tgfoid "
    "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relname IN (:entries, :labels) "
    "AND NOT t.tgisinternal ORDER BY c.relname, t.tgname"
).bindparams(entries=ENTRIES, labels=LABELS)


async def test_umay_journal_read_hides_withdrawn_rows_from_postgres_engine_diagnostics(
    pg_sessions, caplog, monkeypatch
):
    day = datetime(2026, 10, 25, 16, tzinfo=UTC)
    earlier, current = day.replace(microsecond=631741), day.replace(microsecond=631742)
    first, second = uuid4(), uuid4()
    async with pg_sessions.begin() as writer:
        for row_id, event_at in ((first, earlier), (second, current)):
            writer.add(
                ContextJournalEntry(
                    id=row_id,
                    kind="caffeine",
                    answer="value",
                    event_at=event_at,
                    event_precision="exact",
                    timezone="UTC",
                    utc_offset_minutes=0,
                )
            )
        await writer.flush()
        await context_journal.withdraw(writer, uuid4(), first, "UTC")

    logger = pg_sessions.kw["bind"].sync_engine.logger
    monkeypatch.setattr(logger, "disabled", False)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.DEBUG, logger=logger.name)
    async with pg_sessions() as reader:
        # The engine logs a row only when it is fetched, as the journal read fetches its rows.
        (await reader.execute(text("SELECT 'synthetic_journal_control'"))).all()
    assert any("Row ('synthetic_journal_control',)" in row.getMessage() for row in caplog.records)
    caplog.clear()

    reply = await read_health(
        pg_sessions,
        {
            "action": "context_journal",
            "start_date": "2026-10-25",
            "end_date": "2026-10-25",
            "timezone": "UTC",
        },
    )
    assert [row["event_at"] for row in reply["entries"]] == [current.isoformat()]
    assert all(value not in caplog.text for value in ("631741", "631742", "withdrawn"))


@pytest.mark.parametrize("table", TABLES)
async def test_context_journal_tables_refuse_update_delete_truncate(pg_sessions, table):
    async with pg_sessions.begin() as session:
        await session.execute(INSERT[table])
    for sql in (
        f"UPDATE {table} SET kind = kind",
        f"DELETE FROM {table}",
        f"TRUNCATE {table}",
        f"INSERT INTO {table} SELECT * FROM {table} WHERE true "
        "ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind",
    ):
        with pytest.raises(DBAPIError, match=f"{table} keeps every record"):
            async with pg_sessions.begin() as session:
                await session.execute(text("SET LOCAL session_replication_role = replica"))
                await session.execute(text(sql))
    async with pg_sessions() as session:
        assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 1


async def test_migrated_postgres_refuses_invalid_journal_references_and_scores(pg_sessions):
    insert = (
        f"INSERT INTO {ENTRIES} (id, kind, answer, event_at, event_precision, timezone, "
        "utc_offset_minutes, score, label_id, supersedes_id) VALUES "
    )
    fields = "'value', '2026-01-01T00:00:00Z', 'exact', 'UTC', 0"
    first, second = uuid4(), uuid4()
    async with pg_sessions.begin() as writer:
        await writer.execute(
            text(insert + f"(:first, 'caffeine', {fields}, NULL, NULL, NULL)"), {"first": first}
        )
    for values, error in (
        (f"(:second, 'restedness', {fields}, 2.5, NULL, NULL)", "score_range"),
        (f"(:second, 'meal', {fields}, NULL, NULL, :first)", "same kind"),
        (f"(:second, 'meal', {fields}, NULL, NULL, gen_random_uuid())", "predecessor"),
        (f"(:second, 'medication', {fields}, NULL, gen_random_uuid(), NULL)", "label must"),
        (
            f"(:second, 'meal', {fields}, NULL, NULL, :third), "
            f"(:third, 'meal', {fields}, NULL, NULL, :second)",
            "predecessor",
        ),
    ):
        with pytest.raises(IntegrityError, match=error):
            async with pg_sessions.begin() as writer:
                parameters = {"first": first, "second": second, "third": uuid4()}
                await writer.execute(text(insert + values), parameters)
    async with pg_sessions() as reader:
        assert await reader.scalar(text(f"SELECT count(*) FROM {ENTRIES}")) == 1


async def test_migrated_postgres_arbitrates_concurrent_casefolded_labels(pg_sessions, monkeypatch):
    barrier = asyncio.Barrier(2)
    lookup = context_journal._label_by_key
    reads = 0
    errors = []
    engine = pg_sessions.kw["bind"].sync_engine

    def observe_error(context):
        errors.append(context.sqlalchemy_exception)

    async def align_initial_lookups(session, key):
        nonlocal reads
        row = await lookup(session, key)
        if reads < 2:
            reads += 1
            assert row is None
            await barrier.wait()
        return row

    async def create(name):
        async with pg_sessions.begin() as writer:
            return await context_journal.add_label(writer, "medication", name)

    monkeypatch.setattr(context_journal, "_label_by_key", align_initial_lookups)
    event.listen(engine, "handle_error", observe_error)
    try:
        first, second = await asyncio.wait_for(
            asyncio.gather(create("Fixture-Straße-QZ7"), create("fixture-strasse-qz7")), timeout=10
        )
    finally:
        event.remove(engine, "handle_error", observe_error)
    assert errors == []
    assert first[0] == second[0]
    assert sorted([first[1], second[1]]) == [False, True]
    async with pg_sessions() as reader:
        assert await context_journal.journal_labels(reader) == [first[0]]


@pytest.mark.parametrize("source", ["migration", "metadata"])
def test_context_journal_reference_guard_uses_public_tables(database_url, alembic_config, source):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        if source == "migration":
            command.upgrade(alembic_config, "head")
        else:
            Base.metadata.create_all(engine)
        with engine.begin() as writer:
            label = writer.scalar(text(f"{INSERT[LABELS].text} RETURNING id"))
            predecessor = writer.scalar(
                text(f"{INSERT[ENTRIES].text.replace('caffeine', 'medication')} RETURNING id")
            )
            writer.execute(text("CREATE SCHEMA shadow"))
            for table in TABLES:
                writer.execute(text(f"CREATE TABLE shadow.{table} (LIKE public.{table})"))
            writer.execute(text("SET LOCAL search_path TO shadow, pg_catalog"))
            statement = text(
                f"INSERT INTO public.{ENTRIES} (id, kind, answer, event_at, event_precision, "
                "timezone, utc_offset_minutes, label_id, supersedes_id) "
                "VALUES (:id, 'medication', 'value', '2026-01-01T00:00:00Z', "
                "'exact', 'UTC', 0, :label, :predecessor)"
            )
            writer.execute(statement, {"id": uuid4(), "label": label, "predecessor": predecessor})
            assert writer.scalar(text(f"SELECT count(*) FROM public.{ENTRIES}")) == 2
    finally:
        engine.dispose()


@pytest.mark.parametrize("table", TABLES)
async def test_verify_reports_a_missing_context_journal_guard(pg_sessions, table):
    trigger = f"{table}_append_only"
    async with pg_sessions() as session:
        assert await verify_guards(session) == []
    async with pg_sessions.begin() as session:
        await session.execute(text(f"DROP TRIGGER {trigger} ON {table}"))
    async with pg_sessions() as session:
        assert await verify_guards(session) == [f"protective trigger missing: {table}.{trigger}"]


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("start", [CONTEXT_JOURNAL, HEAD], ids=["journal", "atomic-from-head"])
def test_downgrade_refuses_while_journal_rows_exist(database_url, alembic_config, table, start):
    command.upgrade(alembic_config, start)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            connection.execute(INSERT[table])
            triggers = connection.execute(JOURNAL_TRIGGERS).all()
            assert len(triggers) == 5
            assert all(row.tgenabled == "A" for row in triggers)
        with pytest.raises(RuntimeError, match=f"{table} holds rows; downgrade refused"):
            command.downgrade(alembic_config, APPLE_PACKAGES)
        with engine.connect() as connection:
            schema = inspect(connection)
            assert set(TABLES) <= set(schema.get_table_names())
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == start
            if start == HEAD:
                assert READ_SOURCE_TABLES <= set(schema.get_table_names())
                assert "read_source_host" in {
                    column["name"] for column in schema.get_columns("plugin_audit")
                }
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 1
            assert connection.execute(JOURNAL_TRIGGERS).all() == triggers
    finally:
        engine.dispose()
