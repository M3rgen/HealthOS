"""Core host evidence at the PostgreSQL snapshot and streaming boundaries."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from apple_norm_records import quantity
from derived_records import sleep, steps, store, summary
from sqlalchemy import event, insert, text
from test_apple_readers import ingest
from test_host_health_read import DAY, NOW, RESTING, at, request, settings
from test_host_health_steps_spo2 import METRICS, OXYGEN, broken_step_metadata, projection, published

from app.core.normalization import payload_hash
from app.core.providers import DEMO, GARMIN, GOOGLE, HEALTH_KIT, garmin_record_key
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import RestingHeartRate
from app.models.sleep_choices import AUTO, CHOICE_TABLE, MAIN, SleepMainChoiceEvent
from app.services.archive import SleepChoice, record_choice
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection
from app.services.dashboard_views.host_health_read import HealthTrace, read_host_health
from app.services.dashboard_views.sleep_sessions import sleep_view
from app.services.identities import Policy
from app.services.providers import active_archives
from app.services.readers import DashboardQuery

pytestmark = pytest.mark.integration


async def _read(session, trace, *, metric="resting_bpm", include_roles=False, **kwargs):
    spec = request(metric, **kwargs)
    if include_roles:
        spec["include_roles"] = True
    return await read_host_health(
        session,
        spec,
        selection=ArchiveSelection(active_archives(settings()), CORE),
        policy=Policy(),
        trace=trace,
    )


async def _readonly(session):
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


async def _google_value(sessions, metric, key, value):
    source = {"platform": HEALTH_KIT}
    if metric == "steps":
        await store(sessions, "steps", steps(key, value, at(3), source=source))
    elif metric == "spo2":
        await store(sessions, OXYGEN, summary(OXYGEN, key, DAY, source, average=value))
    else:
        await store(sessions, RESTING, summary(RESTING, key, DAY, source, beatsPerMinute=value))


async def test_sleep_roles_match_dashboard_in_the_same_read_only_snapshot(pg_sessions):
    await store(pg_sessions, "sleep", sleep("long", at(8), at(14)), sleep("short", at(16), at(17)))
    query = DashboardQuery(DAY, 1, "Europe/Paris")

    async def compare(reader):
        board = await sleep_view(reader, query=query, settings=settings(), policy=Policy())
        sdk = await _read(
            reader, HealthTrace(), metric="sleep_sessions", zone=query.timezone, include_roles=True
        )
        [day] = board["days"]
        assert sorted(
            (row["start"], row["end"], row["value"], row["role"], row["main_by"])
            for row in sdk["rows"]
        ) == sorted(
            (row["start"], row["end"], row["asleep_seconds"], row["role"], day["main_by"])
            for row in day["sessions"]
        )
        return day["main_by"], day["sessions"][0]["start_local"][11:16]

    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        rule = await compare(reader)
        async with pg_sessions.begin() as writer:
            await record_choice(
                writer,
                choice=SleepChoice(
                    GOOGLE, "FITBIT", "google/sleep/estimate/1", at(16), at(17), "main"
                ),
            )
        assert await compare(reader) == rule == ("rule", "10:00")
    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        assert await compare(reader) == ("user", "18:00")


async def test_sleep_roles_choice_statement_returns_only_latest_per_selected_day(pg_sessions):
    prior = timedelta(days=1)
    await store(
        pg_sessions,
        "sleep",
        sleep("previous", at(8) - prior, at(14) - prior),
        sleep("current", at(8), at(14)),
        sleep("short", at(16), at(17)),
    )
    async with pg_sessions.begin() as writer:
        await writer.execute(
            insert(SleepMainChoiceEvent),
            [
                {
                    "provider": GOOGLE,
                    "source": "FITBIT",
                    "method": "google/sleep/estimate/1",
                    "start_time": at(8) - prior if i % 2 else at(16),
                    "end_time": at(14) - prior if i % 2 else at(17),
                    "action": AUTO if i % 4 < 2 else MAIN,
                }
                for i in range(512)
            ],
        )
        await record_choice(
            writer,
            choice=SleepChoice(GOOGLE, "FITBIT", "google/sleep/estimate/1", at(16), at(18), MAIN),
        )

    engine = pg_sessions.kw["bind"].sync_engine
    choices = []

    def capture(_conn, _cursor, sql, params, _context, _many):
        if CHOICE_TABLE in sql:
            choices.append((sql, params))

    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            page = await _read(
                reader,
                HealthTrace(),
                metric="sleep_sessions",
                first=DAY - prior,
                until=DAY + prior,
                include_roles=True,
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert [(row["role"], row["main_by"]) for row in page["rows"]] == [
            ("main", "user"),
            ("main", "rule"),
            ("additional", "rule"),
        ]
        [(sql, params)] = choices
        connection = await reader.connection()
        plan = await connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
        assert plan.scalar_one()[0]["Plan"]["Actual Rows"] == 2


@pytest.mark.parametrize("coverage", [False, True])
async def test_apple_step_metadata_without_witness_keeps_snapshot_readable(pg_sessions, coverage):
    await broken_step_metadata(pg_sessions)
    trace = HealthTrace()
    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        with pytest.raises(ValueError, match="^read_context_unavailable$"):
            await _read(reader, trace, metric="steps", coverage=coverage)
        assert not trace.rows
        assert await reader.scalar(text("SELECT 1")) == 1

    await store(pg_sessions, "steps", steps("synthetic-preferred", 57, at(1)))
    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        await _read(reader, trace, metric="steps", coverage=coverage)
        [winner] = trace.rows
        assert winner.row["selected"]["provider"] == GOOGLE and winner.row["value"] == 57


@pytest.mark.parametrize("metric", ["resting_bpm", "steps", "spo2"])
async def test_late_record_between_archives_waits_for_next_host_snapshot(
    pg_sessions, monkeypatch, metric
):
    await _google_value(pg_sessions, metric, "relay", 43)
    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        stream = reader.stream

        async def publish_after_google(*args, **kwargs):
            result = await stream(*args, **kwargs)
            if not published:
                async with pg_sessions.begin() as writer:
                    if metric == "resting_bpm":
                        writer.add(
                            RestingHeartRate(
                                provider=GARMIN,
                                google_data_point_id="synthetic:late",
                                source_record_id=f"resting-heart-rate:{DAY}",
                                timestamp=at(0),
                                bpm=57,
                            )
                        )
                    else:
                        writer.add(projection(metric, GARMIN, "synthetic:late", 57))
                published.append(True)
            return result

        published = []
        monkeypatch.setattr(reader, "stream", publish_after_google)
        page = await _read(reader, HealthTrace(), metric=metric)
        [row] = page["rows"]
        assert (row["selected"]["provider"], row["value"]) == (GOOGLE, 43)
        assert published == [True]
        assert await reader.scalar(text("SHOW transaction_read_only")) == "on"
    async with pg_sessions.begin() as reader:
        await _readonly(reader)
        page = await _read(reader, HealthTrace(), metric=metric, cutoff=NOW + timedelta(seconds=1))
        [row] = page["rows"]
        assert (row["selected"]["provider"], row["value"]) == (GARMIN, 57)


@pytest.mark.parametrize("end", ["exhausted", "failed", "cancelled"])
@pytest.mark.parametrize("metric", ["resting_bpm", "steps", "spo2"])
async def test_host_closes_stream_and_leaves_caller_transaction(
    pg_sessions, monkeypatch, end, metric
):
    await _google_value(pg_sessions, metric, "stream", 48)
    async with pg_sessions.begin() as session:
        await _readonly(session)
        stream = session.stream
        opened = []
        entered = asyncio.Event()
        parked = asyncio.Event()

        class WrappedStream:
            def __init__(self, result):
                self.result = result
                self.close = AsyncMock(wraps=result.close)

            async def __aiter__(self):
                async for row in self.result:
                    yield row
                    if end == "failed":
                        raise RuntimeError("synthetic interrupted read")
                    if end == "cancelled":
                        entered.set()
                        await parked.wait()

        async def wrapped(*args, **kwargs):
            result = await stream(*args, **kwargs)
            if not opened:
                opened.append(WrappedStream(result))
                return opened[0]
            return result

        monkeypatch.setattr(session, "stream", wrapped)
        trace = HealthTrace()
        if end == "exhausted":
            page = await _read(session, trace, metric=metric)
            assert page["rows"][0]["value"] == 48
            assert trace.rows
        elif end == "failed":
            with pytest.raises(RuntimeError, match="synthetic interrupted read"):
                await _read(session, trace, metric=metric)
        else:
            task = asyncio.create_task(_read(session, trace, metric=metric))
            await asyncio.wait_for(entered.wait(), timeout=10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if end != "exhausted":
            assert trace.rows == ()
        [result] = opened
        result.close.assert_awaited_once()
        assert result.result.closed
        assert session.in_transaction()
        assert await session.scalar(text("SELECT 1")) == 1
        reader_pid = await session.scalar(text("SELECT pg_backend_pid()"))
    async with pg_sessions.begin() as next_session:
        assert await next_session.scalar(text("SELECT pg_backend_pid()")) == reader_pid
        assert await next_session.scalar(text("SHOW transaction_read_only")) == "off"


async def test_garmin_json_members_stay_narrow_and_window_length_does_not_add_queries(pg_sessions):
    marker = "synthetic-padding" * 65000
    body = {"heartRate": {"restingValue": 52}, "large_fixture": marker}
    async with pg_sessions.begin() as session:
        raw = GarminRawRecord(
            kind="daily-summaries",
            key=str(DAY),
            body=body,
            body_sha256=payload_hash(body),
            first_seen_at=NOW,
        )
        session.add(raw)
        await session.flush()
        source = f"resting-heart-rate:{DAY}"
        key = garmin_record_key("resting-heart-rate", str(DAY), "v2")
        session.add_all(
            [
                RestingHeartRate(
                    provider=GARMIN,
                    google_data_point_id=key,
                    source_record_id=source,
                    timestamp=at(0),
                    bpm=52,
                ),
                GarminDailyProjection(
                    source_record_id=source,
                    normalized_key=key,
                    raw_record_ids={"daily-summaries": raw.id},
                ),
            ]
        )
        raw_id = f"raw.garmin.{raw.id}.{raw.body_sha256}"

    engine = pg_sessions.kw["bind"].sync_engine
    counts = []
    for days in (1, 31):
        statements = []

        def capture(_conn, _cursor, statement, _params, context, _many, *, statements=statements):
            if context.compiled is not None:
                columns = tuple(entry.name for entry in context.compiled._result_columns)
                statements.append((statement, columns))

        async with pg_sessions.begin() as session:
            await _readonly(session)
            event.listen(engine, "before_cursor_execute", capture)
            try:
                trace = HealthTrace()
                result = await _read(
                    session,
                    trace,
                    first=DAY + timedelta(days=1 - days),
                    until=DAY + timedelta(days=1),
                )
            finally:
                event.remove(engine, "before_cursor_execute", capture)
        counts.append(len(statements))
        row = result["rows"][-1]
        assert row["value"] == 52 and row["evidence"]["ids"] == (raw_id,)
        # The Garmin and DEMO archives share this statement shape.
        narrow = [
            columns
            for sql, columns in statements
            if "daily_input_0" in sql and "daily_input_0.body" in sql
        ]
        assert len(narrow) == 2
        for columns in narrow:
            assert "body" not in columns and "body_sha256" in columns
    # Google + Garmin + DEMO + Apple. FIT lacks the selected capability.
    assert counts == [4, 4]


@pytest.mark.parametrize("metric,_unit,_definition,field,value", METRICS)
async def test_new_daily_selects_are_narrow_and_window_independent(
    pg_sessions, metric, _unit, _definition, field, value
):
    if metric == "steps":
        await store(
            pg_sessions,
            "steps",
            # Every Google record here is relayed HealthKit, which ranks below Garmin.
            steps("long", 74, at(5) - timedelta(days=2), at(5), source={"platform": HEALTH_KIT}),
            *(
                steps(
                    f"relay-{i}",
                    i % 4,
                    at(6) + timedelta(seconds=i),
                    source={"platform": HEALTH_KIT},
                )
                for i in range(256)
            ),
        )
        await ingest(
            pg_sessions,
            *(
                quantity(
                    "StepCount",
                    i % 3,
                    "count",
                    at(7) + timedelta(seconds=i),
                    at(8) + timedelta(seconds=i),
                )
                for i in range(256)
            ),
        )
    else:
        await ingest(
            pg_sessions,
            *(
                quantity("OxygenSaturation", i % 13, "%", at(7) + timedelta(seconds=i))
                for i in range(256)
            ),
        )
    await _google_value(pg_sessions, metric, "relay", 27)
    async with pg_sessions.begin() as session:
        raw_id = await published(session, metric, field, value)
        session.add(projection(metric, DEMO, "synthetic:demo", 31))

    engine = pg_sessions.kw["bind"].sync_engine
    statements = []

    def capture(_conn, _cursor, sql, params, context, _many):
        compiled = context.compiled
        columns = tuple(entry.name for entry in compiled._result_columns) if compiled else ()
        statements.append((sql, params, columns))

    for length in (1, 31):
        statements.clear()
        async with pg_sessions.begin() as session:
            event.listen(engine, "before_cursor_execute", capture)
            try:
                await _readonly(session)
                result = await _read(
                    session,
                    HealthTrace(),
                    metric=metric,
                    first=DAY + timedelta(days=1 - length),
                    until=DAY + timedelta(days=1),
                )
            finally:
                event.remove(engine, "before_cursor_execute", capture)
            assert len(result["rows"]) == length
            row = result["rows"][-1]
            assert row["value"] == float(value) and row["evidence"]["ids"] == (raw_id,)
            controls = [sql for sql, _, _ in statements if not sql.startswith("SELECT")]
            assert controls == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
            selects = [
                (sql, params, columns) for sql, params, columns in statements if sql not in controls
            ]
            assert len(selects) == 4
            garmin = [entry for entry in selects if "garmin_raw_records" in entry[0]]
            assert len(garmin) == 2
            for sql, params, columns in garmin:
                assert field in params and " -> " in sql
                assert "body" not in columns and "body_sha256" in columns
            if metric == "steps":
                assert "UNION ALL" in selects[0][0] and "payload_hash" in selects[0][2]
                assert "step_origin" in selects[-1][0] and "apple_origin" in selects[-1][0]
            connection = await session.connection()
            for archive, (sql, params, _) in zip(
                ("google", "garmin", "demo", "apple"), selects, strict=True
            ):
                result = await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params
                )
                plan = result.scalar_one()[0]["Plan"]
                assert plan["Actual Rows"] >= 1
                print(
                    f"{metric} {length=} {archive}: {plan['Node Type']}, "
                    f"rows={plan['Actual Rows']}, buffers="
                    f"{plan['Shared Hit Blocks'] + plan['Shared Read Blocks']}"
                )
