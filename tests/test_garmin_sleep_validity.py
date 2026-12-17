"""Published Garmin sleep signs cannot be hidden by SQL rounding or fallbacks."""

from datetime import timedelta
from decimal import Decimal, DecimalException
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest
from derived_records import sleep, store
from garmin_records import store_page
from sqlalchemy import event, select, update
from test_garmin_normalize import DAY, NOW, garmin_sleep
from test_garmin_step_validity import only_select

from app.models.garmin import (
    GarminApiResponse,
    GarminDailyProjection,
    GarminRawRecord,
    GarminRecordObservation,
)
from app.models.health import SleepSession
from app.services.dashboard_views import sleep_sessions
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.identities.source_precedence import Policy
from app.services.providers.garmin_normalize import build_rows, normalize_window, write_rows
from app.services.providers.garmin_readers import (
    DailyReading,
    archive_bounds,
    daily_values,
    read_daily_values,
)
from app.services.providers.garmin_sleep_values import _raw_number
from app.services.readers import ArchiveTrace
from app.services.readers.dashboard_queries import DashboardQuery

ZONE = ZoneInfo("UTC")
TABLES = (
    GarminApiResponse,
    GarminRawRecord,
    GarminRecordObservation,
    GarminDailyProjection,
    SleepSession,
)
FIELDS = ("sleepTimeSeconds", "awakeSleepSeconds")
FIELDS_COLUMNS = dict(zip(FIELDS, ("duration_seconds", "awake_seconds"), strict=True))


async def snapshot(session):
    return {
        model: (await session.execute(select(model.__table__).order_by(model.id))).all()
        for model in TABLES
    }


async def assert_read(sessions, expected):
    engine = sessions.kw["bind"].sync_engine
    async with sessions() as session:
        before = await snapshot(session)
        event.listen(engine, "before_cursor_execute", only_select)
        try:
            days = await daily_values(session, DAY, DAY, ZONE, metrics=("sleep_seconds",))
            assert days == ({} if expected is None else {DAY: {"sleep_seconds": expected}})
            bounds = await archive_bounds(session, "sleep", DAY, ZONE)
            assert bounds.earliest == bounds.latest == (None if expected is None else DAY)
        finally:
            event.remove(engine, "before_cursor_execute", only_select)
        assert await snapshot(session) == before


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("kind", ["sleep", "sleep-summaries"])
@pytest.mark.parametrize(
    "value",
    [-1, -0.0001, -1e-300, "-0.0001", "-1e-10000", -(10**400), 0, -0.0, "-0e-10000", "1200"],
)
async def test_published_sign_survives_pending_observations_and_reversion(
    sessions, field, kind, value
):
    valid = garmin_sleep(DAY)
    invalid = Decimal(str(value)) < 0
    if field == FIELDS[0]:
        changed = None if Decimal(str(value)) < 1200 else float(value) - 1200
    else:
        changed = None if invalid else 28800 - float(value)
    previous = None
    archived = {model: [] for model in TABLES}
    for index, payload in enumerate((valid, {**valid, field: value}, valid)):
        await store_page(sessions, kind, [payload], NOW + timedelta(minutes=index))
        await assert_read(sessions, previous)  # Pending inputs cannot change publication.
        async with sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
        previous = changed if index == 1 else 27600
        await assert_read(sessions, previous)
        async with sessions() as session:
            before = await snapshot(session)
            # Normalization retains its existing in-place measurement updates;
            # raw evidence and completed projection history are append-only.
            for model in TABLES[:-1]:
                assert before[model][: len(archived[model])] == archived[model]
            archived = before
        async with sessions.begin() as session:
            stats = await normalize_window(session, DAY, DAY)
            assert stats.inserted == stats.updated == 0
            assert await snapshot(session) == before
    async with sessions() as session:
        saved = await snapshot(session)
        assert len(saved[GarminRawRecord]) == 2
        assert len(saved[GarminRecordObservation]) == len(saved[GarminDailyProjection]) == 3
        assert len(saved[SleepSession]) <= 2


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("version", ["v1", "v2", "mixed"])
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("negative", [-1, -0.0001, "-1e-10000"])
async def test_legacy_version_choice_and_normalized_only_rows(
    sessions, field, version, observed, negative
):
    body = garmin_sleep(DAY)
    rows, _ = build_rows({"sleep": {str(DAY): body}}, DAY, DAY, "Synthetic")
    async with sessions.begin() as session:
        for selected in ("v1", "v2") if version == "mixed" else (version,):
            values = {**rows[SleepSession][0]}
            if selected == "v1":
                values["google_data_point_id"] = values["google_data_point_id"].removesuffix(":v2")
                values["duration_seconds"] = 20000
            await write_rows(session, SleepSession, [values])
    expected = 18800 if version == "v1" else 27600
    await assert_read(sessions, expected)
    for index, value in enumerate((28800, negative, 28800)):
        if observed:
            await store_page(
                sessions, "sleep", [{**body, field: value}], NOW + timedelta(minutes=index)
            )
        elif index < 2:
            async with sessions.begin() as session:
                session.add(
                    GarminRawRecord(
                        kind="sleep",
                        key=str(DAY),
                        body={**body, field: value},
                        body_sha256=str(index) * 64,
                        first_seen_at=NOW,
                    )
                )
        await assert_read(sessions, None if index == 1 or not observed and index == 2 else expected)
    async with sessions() as session:
        assert not (await session.scalars(select(GarminDailyProjection))).all()


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("missing", [True, False])
async def test_missing_selected_members_keep_interval_and_awake_fallback(sessions, field, missing):
    body = garmin_sleep(DAY)
    if missing:
        body.pop(field)
    else:
        body[field] = None
    # A present primary must never borrow the alternate's negative member or
    # interpret Google-shaped fields in the Garmin body as sleep evidence.
    body["summary"] = {"sleepTime": "-1s"}
    body["sleepStages"] = [{"stage": "AWAKE", "duration": "-1s"}]
    await store_page(sessions, "sleep", [body], NOW)
    await store_page(sessions, "sleep-summaries", [{**garmin_sleep(DAY), field: -1}], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await assert_read(sessions, 27600 if field == FIELDS[0] else 28800)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("keep_other", [False, True])
async def test_negative_primary_cannot_use_alternate_and_keeps_other_session_on_wake_day(
    sessions, field, keep_other
):
    await store_page(sessions, "sleep", [{**garmin_sleep(DAY), field: -0.0001}], NOW)
    alternate = [garmin_sleep(DAY)]
    previous = DAY - timedelta(days=1)
    if keep_other:
        # The independent session has a different civil key but ends on the same wake day.
        alternate.append({**garmin_sleep(DAY), "calendarDate": str(previous)})
    await store_page(sessions, "sleep-summaries", alternate, NOW)
    async with sessions.begin() as session:
        await normalize_window(session, previous, DAY)
    await assert_read(sessions, 27600 if keep_other else None)
    trace = ArchiveTrace()
    async with sessions() as session:
        reading = DailyReading(("sleep_seconds",), "GARMIN", trace)
        await read_daily_values(session, DAY, DAY, ZONE, reading)
        other = await session.scalar(
            select(GarminRawRecord).where(GarminRawRecord.key == str(previous))
        )
    if keep_other:
        [item] = trace.sleeps[DAY, "GARMIN"]
        assert item.identity[1] == f"sleep:{previous}"
        assert item.evidence.ids == (f"raw.garmin.{other.id}.{other.body_sha256}",)
    else:
        assert trace.sleeps == {}


@pytest.mark.parametrize("field", ["deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds"])
async def test_unused_negative_stage_does_not_change_daily_total(sessions, field):
    await store_page(sessions, "sleep", [{**garmin_sleep(DAY), field: -1}], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await assert_read(sessions, 27600)


async def test_demo_quarantine_and_normalized_negatives_keep_existing_rules(sessions):
    await store_page(sessions, "sleep", [{**garmin_sleep(DAY), FIELDS[0]: -0.0001}], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        prepared, _ = build_rows({"sleep": {str(DAY): garmin_sleep(DAY)}}, DAY, DAY, "Synthetic")
        await write_rows(session, SleepSession, [{**prepared[SleepSession][0], "provider": "DEMO"}])
    async with sessions() as session:
        assert (await daily_values(session, DAY, DAY, ZONE, provider="DEMO"))[DAY][
            "sleep_seconds"
        ] == 27600
    async with sessions.begin() as session:
        await session.execute(
            update(SleepSession).where(SleepSession.provider == "DEMO").values(awake_seconds=-1)
        )
    async with sessions() as session:
        assert (
            await daily_values(session, DAY, DAY, ZONE, metrics=("sleep_seconds",), provider="DEMO")
            == {}
        )
    await store_page(sessions, "sleep", [garmin_sleep(DAY)], NOW + timedelta(minutes=1))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        await session.execute(update(SleepSession).values(is_quarantined=True))
    await assert_read(sessions, None)


async def test_sleep_read_is_one_select_of_two_raw_members_for_many_days(sessions):
    for offset in range(32):
        day = DAY - timedelta(days=offset)
        body = {**garmin_sleep(day), "unread": "x" * 65536}
        body["sleepStartTimestampGMT"] -= offset * 86400000
        body["sleepEndTimestampGMT"] -= offset * 86400000
        await store_page(sessions, "sleep", [body], NOW)
    first = DAY - timedelta(days=31)
    async with sessions.begin() as session:
        await normalize_window(session, first, DAY)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        only_select(conn, cursor, statement, parameters, context, executemany)
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with sessions() as session:
            days = await daily_values(session, first, DAY, ZONE, metrics=("sleep_seconds",))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(days) == 32 and all(d["sleep_seconds"] == 27600 for d in days.values())
    assert len(statements) == 1
    selected = statements[0].split("FROM", 1)[0]
    assert "sleep.body ->" in selected and "sleep_summaries.body ->" in selected
    assert "sleep.body," not in selected and "sleep_summaries.body," not in selected


@pytest.mark.parametrize(
    "token,expected",
    [
        (" -1e-10000 ", "invalid"),
        ('"-1e-10000"', "invalid"),
        ("-0e-10000", Fraction()),
        ('"-0e-10000"', Fraction()),
        ("1e-10000", "invalid"),
        ("null", None),
        ("true", None),
    ],
)
def test_json_numeric_tokens_and_text_keep_sign_and_presence(token, expected):
    if expected == "invalid":
        with pytest.raises((DecimalException, ValueError)):
            _raw_number(token)
    else:
        assert _raw_number(token) == expected


@pytest.mark.parametrize("primary", [None, {}])
async def test_empty_primary_keeps_whole_record_alternate_selection(sessions, primary):
    if primary is not None:
        async with sessions.begin() as session:
            session.add(
                GarminRawRecord(
                    kind="sleep",
                    key=str(DAY),
                    body=primary,
                    body_sha256="a" * 64,
                    first_seen_at=NOW,
                )
            )
    for index, value in enumerate((28800, -0.0001, 28800)):
        await store_page(
            sessions,
            "sleep-summaries",
            [{**garmin_sleep(DAY), "sleepTimeSeconds": value}],
            NOW + timedelta(minutes=index),
        )
        async with sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
        await assert_read(sessions, None if index == 1 else 27600)


async def test_pending_primary_does_not_replace_published_alternate(sessions):
    await store_page(sessions, "sleep-summaries", [garmin_sleep(DAY)], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await store_page(
        sessions,
        "sleep",
        [{**garmin_sleep(DAY), "awakeSleepSeconds": -0.0001}],
        NOW + timedelta(minutes=1),
    )
    await assert_read(sessions, 27600)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await assert_read(sessions, None)


@pytest.mark.parametrize("garmin_first", [False, True])
async def test_invalid_sleep_leaves_google_eligible_without_garmin_alternative(
    sessions, garmin_first
):
    start = NOW.replace(day=6, hour=0)
    await store(
        sessions,
        "sleep",
        sleep(start=start, end=start + timedelta(hours=6), summary={"minutesAsleep": 300}),
    )
    policy = Policy(health=("GARMIN", "FITBIT") if garmin_first else ("FITBIT", "GARMIN"))
    for index, value in enumerate((28800, -0.0001, 28800)):
        await store_page(
            sessions,
            "sleep",
            [{**garmin_sleep(DAY), "sleepTimeSeconds": value}],
            NOW + timedelta(minutes=index),
        )
        async with sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
        async with sessions() as session:
            before = await snapshot(session)
            data = await dashboard_data(session, query=DashboardQuery(DAY, 1, "UTC"), policy=policy)
            day = data["days"][0]
            if index == 1:
                assert day["sleep_seconds"] == 18000
                assert day["sources"]["sleep_seconds"] == {
                    "source": "FITBIT",
                    "label": "Fitbit",
                    "alternatives": [],
                }
            else:
                assert day["sleep_seconds"] == (27600 if garmin_first else 18000)
                assert len(day["sources"]["sleep_seconds"]["alternatives"]) == 1
            assert await snapshot(session) == before


@pytest.mark.parametrize(
    "duration,awake,night_seconds",
    [
        ("99999999999.9995", 1200, None),
        ("100000000005", "100000000001", None),
        (None, 1200, 27600),
    ],
)
async def test_sleep_column_overflow_cannot_become_missing(
    sessions, duration, awake, night_seconds
):
    night = {**garmin_sleep(DAY), "awakeSleepSeconds": awake}
    if duration is None:
        night.pop("sleepTimeSeconds")
    else:
        night["sleepTimeSeconds"] = duration
    await store_page(sessions, "sleep", [night], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    await assert_read(sessions, night_seconds)

    previous = DAY - timedelta(days=1)
    nap = {
        **garmin_sleep(previous),
        "sleepStartTimestampGMT": night["sleepEndTimestampGMT"] + 3_600_000,
        "sleepEndTimestampGMT": night["sleepEndTimestampGMT"] + 4_500_000,
        "sleepTimeSeconds": 900,
        "awakeSleepSeconds": 0,
    }
    await store_page(sessions, "sleep", [nap], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, previous, DAY)
    total = 900 + (night_seconds or 0)
    await assert_read(sessions, total)
    trace = ArchiveTrace()
    async with sessions() as session:
        reading = DailyReading(("sleep_seconds",), "GARMIN", trace)
        assert await read_daily_values(session, DAY, DAY, ZONE, reading) == {
            DAY: {"sleep_seconds": total}
        }
        raw = {
            row.key: f"raw.garmin.{row.id}.{row.body_sha256}"
            for row in await session.scalars(select(GarminRawRecord))
        }
    expected = [(900, (raw[str(previous)],))]
    if night_seconds is not None:
        expected.insert(0, (night_seconds, (raw[str(DAY)],)))
    assert [(item.value, item.evidence.ids) for item in trace.sleeps[DAY, "GARMIN"]] == (expected)


async def every_sleep_reader(sessions):
    """The day as each Garmin sleep reader shows it: value, trace, bound, view, dashboard."""
    query, policy = DashboardQuery(DAY, 1, "UTC"), Policy(health=("GARMIN", "FITBIT"))
    trace = ArchiveTrace()
    async with sessions() as session:
        values = await daily_values(session, DAY, DAY, ZONE, metrics=("sleep_seconds",))
        reading = DailyReading(("sleep_seconds",), "GARMIN", trace)
        await read_daily_values(session, DAY, DAY, ZONE, reading)
        bounds = await archive_bounds(session, "sleep", DAY, ZONE)
        [day] = (await sleep_sessions.sleep_view(session, query=query, policy=policy))["days"]
        [cell] = (await dashboard_data(session, query=query, policy=policy))["days"]
    return (
        values.get(DAY, {}).get("sleep_seconds"),
        [item.value for item in trace.sleeps.get((DAY, "GARMIN"), [])],
        bounds.earliest,
        day["total_seconds"],
        [row["asleep_seconds"] for row in day["sessions"]],
        cell["sleep_seconds"],
    )


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("value", ["-1e-1000", "1e-1000"])
@pytest.mark.parametrize("awake", [1200, 0])
async def test_float_underflow_is_stored_as_rounded_and_never_read_as_zero(
    sessions, field, value, awake
):
    # The column holds Numeric's rounding, not NULL: a NULL duration would read as
    # missing and fall back to the elapsed period. Every reader judges the raw member.
    night = {**garmin_sleep(DAY), "awakeSleepSeconds": awake, field: value}
    await store_page(sessions, "sleep", [night], NOW)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    async with sessions() as session:
        row = await session.scalar(select(SleepSession))
        assert getattr(row, FIELDS_COLUMNS[field]) == 0
    assert await every_sleep_reader(sessions) == (None, [], None, None, [], None)
    await store_page(sessions, "sleep", [garmin_sleep(DAY)], NOW + timedelta(minutes=1))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    assert await every_sleep_reader(sessions) == (27600, [27600], DAY, 27600, [27600], 27600)
