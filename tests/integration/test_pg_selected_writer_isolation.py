"""Every writer that queues daily expiry needs a fresh statement snapshot (unit F, closure).

A writer's trigger queues the cached days its change affects with ``INSERT … SELECT FROM
derived_days``. Under REPEATABLE READ or SERIALIZABLE that SELECT reads the transaction's
snapshot: a key a builder registered and published after the writer's first read is
invisible, nothing is queued, and the published day stays current over a changed input.
Each case below is one trigger of the shared build fence; the case list must cover the
trigger inventory. Every case runs once under READ COMMITTED as the control that its write
really expires a registered key, then under the fixed snapshots in both builder orders.
All values are invented.
"""

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from derived_records import DAY, T0, raw_mutation, store, summary
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.sqlstate import sqlstate
from app.db.postgres import BUILD_LOCK
from app.models import derived_invalidation
from app.models.derived import DerivedDay
from app.models.garmin import (
    GarminApiResponse,
    GarminDailyProjection,
    GarminRawRecord,
    GarminRecordObservation,
)
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.models.manual import ManualMeasurement
from app.models.raw_seen import RawHealthDataSeen
from app.models.sleep_choices import SleepMainChoiceEvent
from app.models.state import RawHealthData
from app.services.dashboard_views import selected_build_context
from app.services.identities import Policy
from app.services.interpretation import derived

pytestmark = pytest.mark.integration

REST = "daily-resting-heart-rate"
HRV = "daily-heart-rate-variability"
SPO2 = "daily-oxygen-saturation"
MIDNIGHT = datetime.combine(DAY, time.min, UTC)
_FENCE = f"pg_advisory_xact_lock_shared({BUILD_LOCK})"


def fenced_triggers() -> set[str]:
    """Every invalidation trigger whose function takes the shared build fence."""
    return {
        name
        for name in derived_invalidation.GUARDS.pg
        if _FENCE in derived_invalidation.GUARDS.functions[f"healthos_{name}"]
    }


@dataclass
class Case:
    seed: Any  # async (sessions) -> state, committed before the writer's snapshot
    write: Any  # async (session, state) -> None, the writer's change


async def _no_seed(sessions):
    return None


def _raw(kind, operation):
    async def seed(sessions):
        return await raw_mutation(sessions, kind, operation)

    async def write(session, statement):
        await session.execute(statement)

    return Case(seed, write)


def _steps_row(name):
    return Steps(
        google_data_point_id=f"synthetic/steps/{name}",
        start_time=T0 + timedelta(hours=8),
        end_time=T0 + timedelta(hours=9),
        count=40,
    )


def _sleep_row(name):
    return SleepSession(
        google_data_point_id=f"synthetic/sleep/{name}",
        start_time=T0 + timedelta(hours=1),
        end_time=T0 + timedelta(hours=7),
        duration_seconds=21600,
    )


def _direct(row, change):
    """Insert, update or delete one normalized row in DAY's window."""

    async def seed(sessions):
        if change == "insert":
            return None
        async with sessions.begin() as session:
            session.add(row("seeded"))
        return row("seeded").google_data_point_id

    async def write(session, identifier):
        model = type(row("probe"))
        if change == "insert":
            session.add(row("written"))
            await session.flush()
        elif change == "update":
            await session.execute(
                update(model)
                .where(model.google_data_point_id == identifier)
                .values(is_quarantined=True)
            )
        else:
            await session.execute(delete(model).where(model.google_data_point_id == identifier))

    return Case(seed, write)


_SUMMARIES = {
    RestingHeartRate: (REST, {"beatsPerMinute": 61}),
    HeartRateVariability: (HRV, {"averageHeartRateVariabilityMilliseconds": 31}),
    OxygenSaturation: (SPO2, {"averagePercentage": 97}),
}


def _daily(model, change):
    """A Google daily summary's normalized row: re-inserted, quarantined or deleted."""
    kind, fields = _SUMMARIES[model]

    async def seed(sessions):
        record = summary(kind, f"daily-{change}", **fields)
        await store(sessions, kind, record)
        async with sessions.begin() as session:
            row = await session.scalar(
                select(model).where(model.google_data_point_id == record["name"])
            )
            assert row is not None
            values = {
                column.key: getattr(row, column.key)
                for column in model.__table__.columns
                if column.key != "id"
            }
            if change == "insert":
                await session.delete(row)
        return values

    async def write(session, values):
        identifier = values["google_data_point_id"]
        if change == "insert":
            await session.execute(insert(model).values(**values))
        elif change == "update":
            await session.execute(
                update(model)
                .where(model.google_data_point_id == identifier)
                .values(is_quarantined=True)
            )
        else:
            await session.execute(delete(model).where(model.google_data_point_id == identifier))

    return Case(seed, write)


def _sighting(change):
    async def seed(sessions):
        record = summary(REST, f"sighted-{change}", beatsPerMinute=61)
        await store(sessions, REST, record)
        async with sessions.begin() as session:
            raw = await session.scalar(
                select(RawHealthData).where(RawHealthData.google_data_point_id == record["name"])
            )
            if change != "insert":
                session.add(RawHealthDataSeen(raw_id=raw.id, last_seen_at=T0 + timedelta(days=1)))
            return raw.id

    async def write(session, raw_id):
        if change == "insert":
            session.add(RawHealthDataSeen(raw_id=raw_id, last_seen_at=T0 + timedelta(days=2)))
            await session.flush()
        elif change == "update":
            await session.execute(
                update(RawHealthDataSeen)
                .where(RawHealthDataSeen.raw_id == raw_id)
                .values(last_seen_at=T0 + timedelta(days=3))
            )
        else:
            await session.execute(
                delete(RawHealthDataSeen).where(RawHealthDataSeen.raw_id == raw_id)
            )

    return Case(seed, write)


async def _manual_write(session, _):
    session.add(ManualMeasurement(metric="weight", value=70, measured_at=T0 + timedelta(hours=8)))
    await session.flush()


async def _flag_seed(sessions):
    async with sessions.begin() as session:
        measurement = ManualMeasurement(
            metric="weight", value=70, measured_at=T0 + timedelta(hours=8)
        )
        session.add(measurement)
        await session.flush()
        return measurement.id


async def _flag_write(session, identifier):
    from app.services.archive import record_flag

    await record_flag(session, identifier, "test", True)


def _apple_records():
    from apple_norm_records import hae_metric, stamp

    return [
        hae_metric(
            "step_count",
            "count",
            {"date": stamp(T0 + timedelta(hours=8)), "qty": 40, "device": "Synthetic device"},
            aggregation="hours",
        )
    ]


async def _apple_seed(sessions):
    """A normalized Apple step hour; the writer then delivers a changed version of it."""
    from app.services.providers import apple_archive
    from app.services.providers.apple_normalize import normalize_records

    async with sessions.begin() as session:
        await normalize_records(
            session, await apple_archive.write_records(session, _apple_records())
        )


async def _apple_write(session, _):
    from dataclasses import replace

    from app.services.providers import apple_archive

    changed = [
        replace(record, body=record.body | {"point": record.body["point"] | {"qty": 60}}, digest="")
        for record in _apple_records()
    ]
    await apple_archive.write_records(session, changed)


async def _projection_seed(sessions):
    from support.daily_validity_garmin import _seed_resting_binding

    await _seed_resting_binding(sessions, "exact", 51)
    async with sessions() as session:
        return await session.scalar(select(GarminDailyProjection.raw_record_ids))


async def _projection_write(session, original):
    from support.daily_validity_garmin import KEY, NORMALIZED_KEY

    session.add(
        GarminDailyProjection(
            source_record_id=KEY,
            raw_record_ids=original | {"other": 123},
            normalized_key=NORMALIZED_KEY,
        )
    )
    await session.flush()


_GARMIN_SOURCE = f"resting-heart-rate:{DAY}"


async def _late_input_seed(sessions):
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="GARMIN",
                google_data_point_id="synthetic-held-published",
                source_record_id=_GARMIN_SOURCE,
                timestamp=MIDNIGHT,
                bpm=60,
                is_quarantined=True,
            )
        )
        session.add(
            GarminDailyProjection(
                source_record_id=_GARMIN_SOURCE,
                normalized_key=None,
                raw_record_ids={"daily-summaries": 42},
            )
        )


async def _late_input_write(session, _):
    from garmin_records import daily_summary

    session.add(
        GarminRawRecord(
            id=42,
            kind="daily-summaries",
            key=str(DAY),
            body=daily_summary(DAY),
            body_sha256="b" * 64,
            first_seen_at=MIDNIGHT,
        )
    )
    await session.flush()


async def _observation_seed(sessions):
    from garmin_records import daily_summary

    async with sessions.begin() as session:
        response = GarminApiResponse(
            fetched_at=MIDNIGHT,
            kind="daily-summaries",
            method="GET",
            path="/synthetic/daily",
            request_sha256="0" * 64,
            attempt=0,
            status_code=200,
            headers={},
            body=b"[]",
            body_sha256="1" * 64,
            body_size=2,
            complete=True,
        )
        session.add(response)
        session.add(
            RestingHeartRate(
                provider="GARMIN",
                google_data_point_id="synthetic-garmin-resting",
                source_record_id=_GARMIN_SOURCE,
                timestamp=MIDNIGHT,
                bpm=60,
            )
        )
        older, newer = (
            GarminRawRecord(
                kind="daily-summaries",
                key=str(DAY),
                body=daily_summary(DAY, resting=resting),
                body_sha256=digest * 64,
                first_seen_at=MIDNIGHT,
            )
            for resting, digest in ((50, "c"), (52, "d"))
        )
        session.add_all([older, newer])
        await session.flush()
        return response.id, older.id


async def _observation_write(session, state):
    response, older = state
    session.add(
        GarminRecordObservation(raw_record_id=older, response_id=response, observed_at=MIDNIGHT)
    )
    await session.flush()


async def _choice_write(session, _):
    session.add(
        SleepMainChoiceEvent(
            provider="GOOGLE",
            source="synthetic-source",
            method="synthetic",
            start_time=T0 + timedelta(hours=1),
            end_time=T0 + timedelta(hours=7),
            action="main",
        )
    )
    await session.flush()


CASES = {
    "derived_raw_health_data_insert": _raw("steps", "insert"),
    "derived_raw_health_data_update": _raw("steps", "payload"),
    "derived_raw_health_data_supersessions_insert": _raw("steps", "supersession"),
    "derived_raw_source_devices_insert": _raw("steps", "device"),
    **{
        f"derived_steps_{change}": _direct(_steps_row, change)
        for change in ("insert", "update", "delete")
    },
    **{
        f"derived_sleep_sessions_{change}": _direct(_sleep_row, change)
        for change in ("insert", "update", "delete")
    },
    **{
        f"derived_{model.__tablename__}_{change}": _daily(model, change)
        for model in _SUMMARIES
        for change in ("insert", "update", "delete")
    },
    **{
        f"derived_raw_health_data_seen_{change}": _sighting(change)
        for change in ("insert", "update", "delete")
    },
    "derived_manual_measurements_insert": Case(_no_seed, _manual_write),
    "derived_manual_measurement_flag_events_insert": Case(_flag_seed, _flag_write),
    "derived_apple_raw_records_insert": Case(_apple_seed, _apple_write),
    "derived_garmin_daily_projections_insert": Case(_projection_seed, _projection_write),
    "derived_garmin_raw_records_insert": Case(_late_input_seed, _late_input_write),
    "derived_garmin_record_observations_insert": Case(_observation_seed, _observation_write),
    "derived_sleep_main_choice_events_insert": Case(_no_seed, _choice_write),
}


def test_every_fenced_trigger_has_a_writer_case():
    assert set(CASES) == fenced_triggers()


# Any spelling of the queue table: optional, possibly quoted schema; quoted or bare name.
_PENDING_WRITE = re.compile(
    r'INSERT\s+INTO\s+(?:"?public"?\s*\.\s*)?"?derived_day_pending"?(?![\w"])', re.IGNORECASE
)
_FUNCTION_NAME = re.compile(
    r'CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:"?public"?\s*\.\s*)?"?(\w+)"?\s*\(',
    re.IGNORECASE,
)
_FENCE_CALL = re.compile(rf"pg_advisory_xact_lock_shared\s*\(\s*{BUILD_LOCK}\s*\)")
_BLOCK_END = re.compile(r"\bEND\s+IF\b|\bEND\s+LOOP\b|\bRETURN\b", re.IGNORECASE)


def emitted_statements():
    """Every statement the guard registry installs on PostgreSQL, extras included."""
    from app.db.guards import REGISTRY

    return [sql for guards in REGISTRY for sql in guards.postgresql_ddl]


def pending_writers(statements):
    """Name (or position) and text of every emitted statement that writes the queue."""
    found = {}
    for index, sql in enumerate(statements):
        if _PENDING_WRITE.search(sql):
            named = _FUNCTION_NAME.search(sql)
            found[named.group(1) if named else f"<statement {index}>"] = sql
    return found


def unfenced_writes(text):
    """Problems of one writer: a fence acquired without the refusal just before it, or an
    insert whose nearest earlier fence sits in a block that has already closed (a sibling
    IF's fence does not cover the next arm). One unconditional fence may cover several
    inserts that follow it in the same block."""
    refusal = derived_invalidation.FRESH_SNAPSHOT_FENCE.removesuffix(
        derived_invalidation.SHARED_FENCE
    )
    problems = []
    fences = [match.start() for match in _FENCE_CALL.finditer(text)]
    for position in fences:
        statement = text.rfind("PERFORM", 0, position)
        if statement < 0 or not text[:statement].endswith(refusal):
            problems.append(f"fence at {position} without the refusal")
    for write in _PENDING_WRITE.finditer(text):
        earlier = [position for position in fences if position < write.start()]
        if not earlier:
            problems.append(f"insert at {write.start()} without a fence")
        elif _BLOCK_END.search(text, earlier[-1], write.start()):
            problems.append(f"insert at {write.start()} outside its fence's block")
    return problems


def test_every_pending_writer_refuses_a_fixed_snapshot_first():
    """Found by what the installed DDL writes, not by the fence's spelling or the function
    registry: every emitted statement that inserts into derived_day_pending is a case above,
    and every insert follows the fresh-snapshot refusal and the fence of its own block."""
    from app.db.guards import definitions

    writers = pending_writers(emitted_statements())
    _, _, triggers = definitions()
    by_function = {function: trigger for _, trigger, function in triggers}
    assert {by_function.get(name, name) for name in writers} == set(CASES)
    assert {name: unfenced_writes(text) for name, text in writers.items()} == dict.fromkeys(
        writers, []
    )


def _raw_update(statements):
    (index,) = (
        i
        for i, sql in enumerate(statements)
        if "FUNCTION healthos_derived_raw_health_data_update() RETURNS" in sql
    )
    return index


@pytest.mark.parametrize("fence", [1, 2], ids=["second-fence", "third-fence"])
def test_a_removed_sibling_fence_is_found(fence):
    statements = emitted_statements()
    index = _raw_update(statements)
    text, block = statements[index], derived_invalidation.FRESH_SNAPSHOT_FENCE
    starts = [match.start() for match in re.finditer(re.escape(block), text)]
    assert len(starts) == 3
    mutated = text[: starts[fence]] + text[starts[fence] + len(block) :]
    assert unfenced_writes(text) == []
    assert unfenced_writes(mutated), "an insert after a removed sibling fence passed"


@pytest.mark.parametrize(
    "spelling",
    ['public."derived_day_pending"', '"public"."derived_day_pending"', "DERIVED_DAY_PENDING"],
)
def test_a_quoted_queue_write_in_an_extra_statement_is_found(spelling):
    shadow = (
        "CREATE FUNCTION healthos_shadow_writer() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN\n    INSERT INTO "
        + spelling
        + " (xact, day, timezone, method) SELECT 1, d.day, d.timezone, d.method "
        "FROM public.derived_days d;\n    RETURN NULL;\nEND\n$$"
    )
    writers = pending_writers([*emitted_statements(), shadow])
    assert "healthos_shadow_writer" in writers
    assert unfenced_writes(writers["healthos_shadow_writer"])


def test_the_shared_unconditional_fences_are_accepted():
    """Twelve writers take one unconditional fence for two inserts; that stays valid."""
    writers = pending_writers(emitted_statements())
    shared = [
        name
        for name, text in writers.items()
        if len(_FENCE_CALL.findall(text)) == 1 and len(_PENDING_WRITE.findall(text)) == 2
    ]
    assert len(shared) == 12, shared
    assert all(unfenced_writes(writers[name]) == [] for name in shared)


def _day(name):
    if name == "derived_garmin_daily_projections_insert":
        from support.daily_validity_garmin import DAY as GARMIN_DAY

        return GARMIN_DAY
    return DAY


async def _register(builder, day, contexts):
    """Under the exclusive fence: register the cold keys and publish them as built."""
    assert await derived.build_fence(builder)
    for context in contexts:
        await derived.register_range(builder, day, day, "UTC", context=context)
    await builder.execute(
        update(DerivedDay)
        .where(DerivedDay.day == day)
        .values(built_revision=DerivedDay.revision, build_count=1, result={"synthetic": True})
    )


async def _keys(sessions, day):
    async with sessions() as session:
        rows = await session.execute(
            select(DerivedDay.method, DerivedDay.revision, DerivedDay.built_revision).where(
                DerivedDay.day == day
            )
        )
        return {method: (revision, built) for method, revision, built in rows}


async def _until_settled(sessions, task):
    async with sessions() as probe, asyncio.timeout(10):
        while not task.done() and not await probe.scalar(  # noqa: ASYNC110
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND database = "
                "(SELECT oid FROM pg_database WHERE datname = current_database()))"
            )
        ):
            await asyncio.sleep(0.01)  # poll interval of the bounded pg_locks wait


SCHEDULES = [
    ("READ COMMITTED", "builder-commits-first"),
    ("REPEATABLE READ", "builder-commits-first"),
    ("REPEATABLE READ", "builder-holds-fence"),
    ("SERIALIZABLE", "builder-commits-first"),
]


@pytest.mark.parametrize(("isolation", "order"), SCHEDULES)
@pytest.mark.parametrize("trigger", sorted(CASES))
async def test_pg_selected_input_writer_needs_a_fresh_snapshot(
    pg_sessions, trigger, isolation, order
):
    case = CASES[trigger]
    day = _day(trigger)
    contexts = (None, selected_build_context(policy=Policy()))
    state = await case.seed(pg_sessions)
    refused = None
    async with pg_sessions() as writer:
        await writer.execute(text(f"SET TRANSACTION ISOLATION LEVEL {isolation}"))
        await writer.execute(text("SET LOCAL statement_timeout = '8s'"))
        await writer.execute(select(RawHealthData.id).limit(1))  # the snapshot starts here
        assert await _keys(pg_sessions, day) == {}  # every key is cold
        try:
            if order == "builder-commits-first":
                async with pg_sessions.begin() as builder:
                    await _register(builder, day, contexts)
                await case.write(writer, state)
            else:
                async with pg_sessions.begin() as builder:
                    await _register(builder, day, contexts)
                    task = asyncio.create_task(case.write(writer, state))
                    await _until_settled(pg_sessions, task)
                await asyncio.wait_for(task, 30)
            await writer.commit()
        except DBAPIError as error:
            refused = error
            await writer.rollback()
    keys = await _keys(pg_sessions, day)
    assert len(keys) == 2, keys
    expired = sorted(method for method, (revision, built) in keys.items() if revision > built)
    if isolation == "READ COMMITTED":
        # The control: this write really expires a registered key of the day.
        assert refused is None, refused
        assert expired, f"{trigger}: the write queued nothing even under READ COMMITTED"
    else:
        assert refused is not None, f"{trigger}: committed under {isolation}, expired {expired}"
        assert sqlstate(refused.orig) == "25000", refused
        assert (
            "derived day inputs are written under read committed only "
            f"(this transaction: {isolation.lower()})"
        ) in str(refused.orig)
        assert expired == [], expired


def _documented_isolation_checks() -> list[str]:
    """The runbook's two owner commands, as written: the server default and the listing of
    role and database settings."""
    from pathlib import Path

    page = (Path(__file__).resolve().parents[2] / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    heading = "## Writes of daily inputs need READ COMMITTED\n"
    assert page.count(heading) == 1
    section = page.split(heading, 1)[1].split("\n## ", 1)[0]
    return re.findall(
        r'docker compose exec postgres psql -U health -d health -c "(.+?)"\n', section
    )


def _documented_reset(login: str, database: str) -> str:
    """The runbook's removal for a row naming both a login and a database, as written."""
    from pathlib import Path

    page = (Path(__file__).resolve().parents[2] / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    flat = " ".join(page.split())
    (statement,) = re.findall(
        r"`(ALTER ROLE <login> IN DATABASE <database> RESET default_transaction_isolation)` "
        r"for a row with both",
        flat,
    )
    return statement.replace("<login>", login).replace("<database>", f'"{database}"')


def test_pg_documented_isolation_checks_see_the_runtime_login(database_url, alembic_config):
    """A setting made on the runtime login alone: the owner's SHOW cannot see it, the
    documented listing does, that login's transactions do run under it, the owner's
    migration does not, and the documented removal for that login and database clears it
    (invented role and password, dropped at the end)."""
    import uuid

    import psycopg
    from alembic import command
    from sqlalchemy import make_url

    show, listing = _documented_isolation_checks()
    url = make_url(database_url)
    role, password = f"healthos_app_probe_{uuid.uuid4().hex[:8]}", "invented-probe-password"
    plain = database_url.replace("postgresql+asyncpg://", "postgresql://")
    with psycopg.connect(plain, autocommit=True) as owner:
        database = owner.execute("SELECT current_database()").fetchone()[0]
        owner.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        try:

            def mine():
                return [row for row in owner.execute(listing).fetchall() if row[0] == role]

            assert owner.execute(show).fetchone() == ("read committed",)
            assert mine() == []
            owner.execute(
                f'ALTER ROLE {role} IN DATABASE "{database}" '
                "SET default_transaction_isolation = 'repeatable read'"
            )
            assert owner.execute(show).fetchone() == ("read committed",)
            assert mine() == [(role, database, ["default_transaction_isolation=repeatable read"])]
            with psycopg.connect(
                host=url.host, port=url.port, dbname=database, user=role, password=password
            ) as runtime:
                level = runtime.execute("SHOW transaction_isolation").fetchone()
                assert level == ("repeatable read",)
            # A setting on one login does not reach the other: 0063 runs as the owner.
            command.upgrade(alembic_config, "head")
            owner.execute(_documented_reset(role, database))
            assert mine() == []
            with psycopg.connect(
                host=url.host, port=url.port, dbname=database, user=role, password=password
            ) as runtime:
                level = runtime.execute("SHOW transaction_isolation").fetchone()
                assert level == ("read committed",)
        finally:
            owner.execute(f"DROP ROLE {role}")
