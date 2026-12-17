"""Literal row-7 witnesses shared by the two database test lanes."""

from contextlib import aclosing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from uuid import UUID
from zoneinfo import ZoneInfo

from apple_fixtures import hae_body, hae_metric
from derived_records import sleep, steps, store
from sqlalchemy import select, text, update
from test_apple_readers import ingest

from app.apple.hae import parse_hae
from app.core.config import Settings
from app.core.providers import APPLE, apple_record_key
from app.models.health import SleepSession
from app.models.state import RawHealthData
from app.services.archive import SleepChoice, record_choice
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.dashboard_views.sleep_sessions import (
    SleepChoiceQuery,
    choose_main_sleep,
    sleep_view,
)
from app.services.interpretation.google_daily_readers import read_sleep
from app.services.interpretation.sleep_estimate import sleep_estimate
from app.services.interpretation.sleep_timeline import sleep_timeline
from app.services.providers import apple_sleep, garmin_sleep_values
from app.services.providers.apple_normalize import prepare_record
from app.services.readers import ArchiveTrace, DashboardQuery, DashboardSources, daily_window

DAY = date(2026, 9, 29)
ZONE = ZoneInfo("UTC")
MIDNIGHT = datetime(2026, 9, 29, tzinfo=UTC)
STOP = MIDNIGHT + timedelta(days=1)
WINDOW = daily_window(DAY, 1, ZONE)

TAILS = (
    (
        ("02:44:59.422", "03:46:31.582", "04:00:00"),
        10800.0,
        "sleep.b0e81ba33d4c64daadf4e9dbbf5ed004",
    ),
    (("02:00:00.001", "05:00:00.005"), 14400.005, "sleep.798a8e29a1a3dac27e20d0bbfb47bf31"),
)
ORDER_CASES = ("stage-close-flush", "summary", "google", "garmin", "roles", "choice")
EXACT_CASES = (
    "apple-summary",
    "disjoint",
    "parser",
    "sweep",
    "timeline",
    "threshold-role",
    "sweep-readers",
)
ADMISSIONS = (
    ("apple-zero", 0),
    ("apple-awake-only", None),
    ("apple-equal-end", None),
    ("apple-legacy-equal-end", None),
    ("apple-legacy-negative-zero", None),
    ("apple-missing-end", 900),
    ("apple-negative-revision", None),
    ("apple-negative-part", None),
    ("garmin-zero", 0),
    ("garmin-zero-upper-bound", None),
    ("garmin-negative-remainder", 900),
    ("google-zero", 0),
    ("google-restless-zero", 0),
    ("google-zero-upper-bound", None),
    ("google-negative-remainder", 900),
    ("google-equal-end", None),
    ("google-date-shape", None),
)


def clock(hms):
    return datetime.fromisoformat(f"{DAY}T{hms}+00:00")


def point(start, end, **fields):
    result = {"start": start.isoformat(), "source": "Watch", **fields}
    if end is not None:
        result["end"] = end.isoformat()
    return result


def night(start, end, **fields):
    return {
        "sleepStart": start.isoformat(),
        "sleepEnd": end.isoformat(),
        "source": "Watch",
        **fields,
    }


def records(points, units="s"):
    return parse_hae(hae_body(metrics=[hae_metric("sleep_analysis", units, *points)]), {}).records


def projection(name, start, end, *, provider="APPLE", **fields):
    return SleepSession(
        provider=provider, google_data_point_id=name, start_time=start, end_time=end, **fields
    )


async def scans(session, reverse):
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(text(f"PRAGMA reverse_unordered_selects = {int(reverse)}"))


async def rank(sessions, reverse):
    """Assign opposite UUID ranks by logical key. Leave raw IDs and publication order alone."""
    async with sessions.begin() as session:
        ordered = (await session.scalars(select(SleepSession.google_data_point_id))).all()
        ordered = sorted(ordered, reverse=reverse)
        for index, name in enumerate(ordered, start=1):
            await session.execute(
                update(SleepSession)
                .where(SleepSession.google_data_point_id == name)
                .values(id=UUID(int=index))
            )
        actual = (
            await session.scalars(
                select(SleepSession.google_data_point_id).order_by(SleepSession.id)
            )
        ).all()
        assert actual == ordered


async def add_projections(sessions, rows, reverse):
    ordered = sorted(rows, key=lambda row: row.google_data_point_id, reverse=reverse)
    async with sessions.begin() as session:
        for index, row in enumerate(ordered, start=1):
            row.id = UUID(int=index)
            session.add(row)


def apple_settings(sources="apple"):
    return Settings(_env_file=None, app_env="test", healthos_sources=sources)


async def check_apple_tail(sessions, vector, reverse, scan):
    ends, total, expected = vector
    fragments = [
        point(clock("01:00:00"), clock(end), value=stage)
        for end, stage in zip(ends, ("Core", "Deep", "REM"), strict=False)
    ]
    if len(ends) == 3:
        # Equivalent UTC spelling puts Core, Deep and REM in logical point-key order.
        for fragment in fragments:
            fragment["end"] = fragment["end"].replace("+00:00", " +0000")
    await ingest(sessions, *records(fragments, "hr"))
    await store(sessions, "steps", steps("literal", 45, clock("08:00:00")))
    await rank(sessions, reverse)
    async with sessions() as session:
        await scans(session, scan)
        configured = apple_settings()
        result = await selected_build_context(configured).build(session, DAY, "UTC")
        [picked] = result.sleep.sessions
        assert (picked.value, picked.role, picked.key) == (total, "main", expected)
        assert result.sleep.total_seconds == result.selected["sleep_seconds"].value == total
        assert (result.sleep.main_session_key, result.sleep.main_by, result.sleep.choice_stale) == (
            expected,
            "rule",
            False,
        )
        [stream] = [row for row in result.streams if row.metric == "sleep_seconds"]
        assert stream.value == total and [obs.value for obs in stream.observations] == [total]
        [view] = (
            await sleep_view(session, query=DashboardQuery(DAY, 1, "UTC"), settings=configured)
        )["days"]
        assert [(row["asleep_seconds"], row["role"]) for row in view["sessions"]] == [
            (total, "main")
        ]


async def _ordered_apple(sessions, kind, reverse, scan):
    start = clock("01:00:00")
    second = timedelta(seconds=1)
    if kind == "stage-close-flush":
        bounds = (
            ("alpha", "A", start, start + second),
            ("beta", "B", start, start + 2 * second),
            ("next", "B", start + timedelta(hours=2), start + timedelta(hours=2, seconds=3)),
        )
        rows = [
            projection(name, a, b, device=device, source_record_id=f"hae:{name}:core")
            for name, device, a, b in bounds
        ]
        expected = [1, 2, 3]
    else:
        end = start + 10 * second
        rows = [
            projection(
                "a", start + second, end, source_record_id="hae:n:night", duration_seconds=9
            ),
            projection(
                "b", start + 2 * second, end, source_record_id="hae:n:night", duration_seconds=8
            ),
        ]
        expected = [9, 8]
    await add_projections(sessions, rows, reverse)
    async with sessions() as session:
        await scans(session, scan)
        trace = ArchiveTrace()
        await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace)
        [listed] = trace.sleeps.values()
        assert [row.value for row in listed] == expected
        members = {("sleep_sessions", row.id): 0 for row in rows}
        assert [
            row.value for row in await apple_sleep.recover_apple_sleep(session, STOP, members)
        ] == expected


async def _ordered_provider(sessions, provider, reverse, scan):
    one, two, end = [MIDNIGHT + timedelta(seconds=n) for n in (1, 2, 10)]
    if provider == "google":
        await store(sessions, "sleep", sleep("z", one, end), sleep("a", two, end))
        await rank(sessions, reverse)
    else:
        await add_projections(
            sessions,
            [
                projection(
                    "z",
                    one,
                    end,
                    provider="GARMIN",
                    source_record_id="sleep:z",
                    duration_seconds=9,
                    awake_seconds=0,
                ),
                projection(
                    "a",
                    two,
                    end,
                    provider="GARMIN",
                    source_record_id="sleep:a",
                    duration_seconds=8,
                    awake_seconds=0,
                ),
            ],
            reverse,
        )
    async with sessions() as session:
        await scans(session, scan)
        if provider == "google" and session.get_bind().dialect.name == "sqlite":
            direction = "DESC" if reverse else "ASC"
            await session.execute(
                text(
                    "CREATE INDEX test_sleep_wake ON raw_health_data "
                    f"(data_type, source_end_time, source_start_time {direction})"
                )
            )
        trace = ArchiveTrace()
        if provider == "google":
            await read_sleep(session, WINDOW, ZONE, DashboardSources(), {}, trace)
        else:
            async with aclosing(
                garmin_sleep_values.iter_sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace)
            ) as days:
                assert dict([item async for item in days]) == {DAY: 9}
        [listed] = trace.sleeps.values()
        assert [(row.start, row.value) for row in listed] == [(one, 9), (two, 8)]
        if provider == "google":
            raw_ids = {
                key: identifier
                for key, identifier in await session.execute(
                    select(RawHealthData.google_data_point_id, RawHealthData.id)
                )
            }
            for row in listed:
                key, raw_id = row.identity
                assert raw_id == str(raw_ids[key])


async def _paired_roles(sessions, reverse, scan):
    a, b, c = [clock(value) for value in ("01:00:00", "03:00:00", "04:00:00")]
    await add_projections(
        sessions,
        [
            projection("z", a, c, device="Alpha", source_record_id="hae:z:core"),
            projection("a", a, b, device="Beta", source_record_id="hae:a:core"),
            projection("b", b, c, device="Beta", source_record_id="hae:b:deep"),
        ],
        reverse,
    )
    async with sessions.begin() as session:
        await scans(session, scan)
        context = selected_build_context(apple_settings())
        day = (await context.build(session, DAY, "UTC")).sleep
        assert [(row.role, row.evidence.count) for row in day.sessions] == [
            ("main", 1),
            ("additional", 2),
        ]
        assert day.sessions[0].key == day.sessions[1].key == day.main_session_key
        main = day.sessions[0]
        await record_choice(
            session, choice=SleepChoice("APPLE", "HEALTH_KIT", main.method_version, a, c, "main")
        )
        stale = (await context.build(session, DAY, "UTC")).sleep
        assert (stale.choice_stale, stale.main_by) == (True, "rule")
        assert [row.role for row in stale.sessions] == ["main", "additional"]


async def _chosen_nap(sessions, reverse, scan):
    await store(
        sessions,
        "sleep",
        sleep("night", clock("01:00:00"), clock("04:00:00")),
        sleep("nap", clock("10:00:00"), clock("10:15:00")),
    )
    await rank(sessions, reverse)
    async with sessions.begin() as session:
        await scans(session, scan)
        context = selected_build_context()
        auto = (await context.build(session, DAY, "UTC")).sleep
        assert auto.main_by == "rule"
        [nap] = [row for row in auto.sessions if row.value == 900]
        await choose_main_sleep(session, query=SleepChoiceQuery(DAY, "UTC", nap.key, "main"))
        user = (await context.build(session, DAY, "UTC")).sleep
        assert (user.main_session_key, user.main_by, user.choice_stale) == (nap.key, "user", False)
        await choose_main_sleep(session, query=SleepChoiceQuery(DAY, "UTC", nap.key, "auto"))
        assert (await context.build(session, DAY, "UTC")).sleep == auto


async def check_order(sessions, kind, reverse, scan):
    if kind in {"stage-close-flush", "summary"}:
        await _ordered_apple(sessions, kind, reverse, scan)
    elif kind in {"google", "garmin"}:
        await _ordered_provider(sessions, kind, reverse, scan)
    elif kind == "roles":
        await _paired_roles(sessions, reverse, scan)
    else:
        await _chosen_nap(sessions, reverse, scan)


async def _summary_precision(sessions, reverse, scan):
    [record] = records(
        [night(clock("01:00:00"), clock("04:20:00"), core="10799.9994999999999999999999999")]
    )
    for precision in (28, 60):
        with localcontext() as context:
            context.prec = precision
            [(model, values)], reasons = prepare_record(record)
            assert not any(context.flags.values())
        assert model is SleepSession and not reasons
        assert values["duration_seconds"] == Decimal("10799.999")
    await ingest(sessions, record)
    await rank(sessions, reverse)
    async with sessions() as session:
        await scans(session, scan)
        [day] = (
            await sleep_view(
                session, query=DashboardQuery(DAY, 1, "UTC"), settings=apple_settings()
            )
        )["days"]
        assert day["total_seconds"] == 10799.999 and day["main_by"] is None


async def _disjoint(sessions, reverse, scan):
    rows = [
        projection(
            str(i),
            MIDNIGHT + timedelta(minutes=5 * i),
            MIDNIGHT + timedelta(minutes=5 * i + 2),
            source_record_id=f"hae:{i}:night",
            duration_seconds=Decimal(value),
        )
        for i, value in enumerate(("0.002", "89.996", "0.002"))
    ]
    await add_projections(sessions, rows, reverse)
    async with sessions() as session:
        await scans(session, scan)
        assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE) == {DAY: 90}


def _parser():
    row = projection("parser", MIDNIGHT, MIDNIGHT + timedelta(seconds=1))
    stages = [{"stage": "awake", "duration": value} for value in ("1s", "4e-28s", "4e-28s")]
    assert sleep_estimate([(row, {"stages": stages})]).seconds is None
    assert sleep_estimate([(row, {"stages": stages[::-1]})]).seconds is None
    precise = sleep_estimate([(row, {"summary": {"minutesAsleep": "0.0009765625"}})])
    assert precise.seconds == 0.05859375


def _sweep(reverse):
    start, middle, end, late = [
        clock(value) for value in ("01:00:00", "02:00:00", "03:00:00", "04:00:00")
    ]
    half, full = projection("half", start, end), projection("full", middle, late)
    for minutes, expected in ((60, 7200), (0, 3600)):
        rows = [(half, {"summary": {"minutesAsleep": minutes}}), (full, {})]
        assert sleep_estimate(rows[::-1] if reverse else rows).seconds == expected
    boundary = projection(
        "boundary", start, start + timedelta(seconds=16601), duration_seconds=10800, awake_seconds=0
    )
    assert sleep_estimate([(boundary, None)]).seconds == 10800.0
    assert sleep_estimate([(boundary, {"summary": {"minutesAsleep": 180}})]).seconds == 10800.0
    tenth = projection(
        "tenth",
        start,
        start + timedelta(seconds=1),
        duration_seconds=Decimal("0.300"),
        awake_seconds=Decimal("0.100"),
    )
    assert sleep_estimate([(tenth, None)]).seconds == 0.2


def _timeline(reverse):
    start, middle, end = [clock(value) for value in ("01:00:00", "01:00:00.1", "01:00:00.3")]
    stages = [
        {"stage": "deep", "startTime": left.isoformat(), "endTime": right.isoformat()}
        for left, right in ((start, middle), (middle, end))
    ]
    data = sleep_timeline(
        [(projection("timeline", start, end), {"stages": stages[::-1] if reverse else stages})]
    )
    assert data["timeline_stage_seconds"] == {"deep": 0.3}
    assert data["stage_total_differences_seconds"] == {"deep": 0.0}
    assert (
        data["covered_session_seconds"],
        data["session_total_seconds"],
        data["known_seconds"],
    ) == (0.3, 0.3, 0.3)


async def _submicro_threshold(sessions, reverse, scan):
    await store(
        sessions,
        "sleep",
        sleep(
            "below",
            clock("01:00:00"),
            clock("05:00:00"),
            summary={"minutesAsleep": "179.999999999999999999999999"},
        ),
        sleep(
            "exact",
            clock("01:00:00") - timedelta(days=1),
            clock("05:00:00") - timedelta(days=1),
            summary={"minutesAsleep": "180"},
        ),
    )
    await rank(sessions, reverse)
    async with sessions() as session:
        await scans(session, scan)
        context = selected_build_context()
        for day, role, main_by in (
            (DAY, "additional", None),
            (DAY - timedelta(days=1), "main", "rule"),
        ):
            result = (await context.build(session, day, "UTC")).sleep
            [row] = result.sessions
            assert (row.value, row.role, result.main_by) == (10800.0, role, main_by)


async def _reader_trace_measure(sessions, reverse, scan):
    start = clock("01:00:00")
    end = start + timedelta(seconds=16601)
    await store(sessions, "sleep", sleep("precise", start, end, summary={"minutesAsleep": 180}))
    async with sessions.begin() as session:
        session.add(
            projection(
                "garmin-precise",
                start,
                end,
                provider="GARMIN",
                source_record_id="sleep:precise",
                duration_seconds=10800,
                awake_seconds=0,
            )
        )
    await rank(sessions, reverse)
    async with sessions() as session:
        await scans(session, scan)
        google = ArchiveTrace()
        reads = {}
        await read_sleep(session, WINDOW, ZONE, DashboardSources(), reads, google)
        assert reads["FITBIT"].days[DAY]["sleep_seconds"].value == 10800.0
        garmin = ArchiveTrace()
        async with aclosing(
            garmin_sleep_values.iter_sleep_days(session, MIDNIGHT, STOP, ZONE, trace=garmin)
        ) as days:
            assert dict([item async for item in days]) == {DAY: 10800.0}
        for trace in (google, garmin):
            [listed] = trace.sleeps.values()
            [item] = listed
            assert (item.start, item.end, item.value, item.exact_seconds) == (
                start,
                end,
                10800.0,
                10800,
            )


async def check_exact(sessions, kind, reverse, scan):
    if kind == "apple-summary":
        await _summary_precision(sessions, reverse, scan)
    elif kind == "disjoint":
        await _disjoint(sessions, reverse, scan)
    elif kind == "parser":
        _parser()
    elif kind == "sweep":
        _sweep(reverse)
    elif kind == "threshold-role":
        await _submicro_threshold(sessions, reverse, scan)
    elif kind == "sweep-readers":
        await _reader_trace_measure(sessions, reverse, scan)
    else:
        _timeline(reverse)


async def _apple_admission(sessions, kind):
    start, end = clock("01:00:00"), clock("02:00:00")
    points = {
        "zero": [night(start, end, totalSleep=0)],
        "awake-only": [point(start, end, value="Awake")],
        "equal-end": [point(start, start, value="Core", qty=3600)],
        "legacy-equal-end": [point(start, start, value="Core", qty=3600)],
        "legacy-negative-zero": [night(start, end, totalSleep="-0.0001")],
        "missing-end": [point(start, None, value="Core", qty=900)],
        "negative-revision": [
            night(start, end, totalSleep=3600),
            night(clock("00:30:00"), end, totalSleep="-0.0001"),
        ],
        "negative-part": [night(start, end, core=1800, deep=-300)],
    }[kind]
    raw = records(points)
    await ingest(sessions, *raw)
    if kind.startswith("legacy-"):
        [record] = raw
        normalized = apple_record_key(record.channel, record.kind, record.key)
        async with sessions.begin() as session:
            if kind == "legacy-equal-end":
                # Seed the historically inferred interval behind the explicit equal endpoints.
                session.add(
                    projection(
                        normalized,
                        start,
                        end,
                        provider=APPLE,
                        source_record_id="hae:legacy:core",
                        duration_seconds=3600,
                    )
                )
            else:
                await session.execute(
                    update(SleepSession)
                    .where(SleepSession.google_data_point_id == normalized)
                    .values(duration_seconds=0)
                )


async def _google_admission(sessions, kind):
    start, end = clock("01:00:00"), clock("02:00:00")
    await store(sessions, "sleep", sleep("original", start, end))
    if kind == "date-shape":
        corrected = sleep("original", start, end)
        corrected["startTime"], corrected["endTime"] = start.isoformat(), end.isoformat()
        corrected["sleep"] = {
            "date": {"year": 2026.0, "month": 9.0, "day": 29.0},
            "summary": {"minutesAsleep": 0},
        }
        await store(sessions, "sleep", corrected)
        return
    payload = {
        "zero": {"summary": {"minutesAsleep": 0}},
        "restless-zero": {"stages": [{"stage": "restless", "duration": "3600s"}]},
        "zero-upper-bound": {"duration": "0s"},
        "negative-remainder": {"stages": [{"stage": "awake", "duration": "3601s"}]},
        "equal-end": {"summary": {"minutesAsleep": 0}},
    }[kind]
    await store(
        sessions,
        "sleep",
        sleep("original", start, start if kind == "equal-end" else end, **payload),
    )
    if kind == "negative-remainder":
        await store(sessions, "sleep", sleep("nap", clock("01:15:00"), clock("01:30:00")))


async def _garmin_admission(sessions, kind, reverse):
    start, end = clock("01:00:00"), clock("02:00:00")
    duration, awake = {
        "zero": (3600, 3600),
        "zero-upper-bound": (0, None),
        "negative-remainder": (3600, 3601),
    }[kind]
    rows = [
        projection(
            "original",
            start,
            end,
            provider="GARMIN",
            duration_seconds=duration,
            awake_seconds=awake,
            source_record_id="sleep:original",
        )
    ]
    if kind == "negative-remainder":
        rows.append(
            projection(
                "nap",
                clock("01:15:00"),
                clock("01:30:00"),
                provider="GARMIN",
                duration_seconds=900,
                awake_seconds=0,
                source_record_id="sleep:nap",
            )
        )
    await add_projections(sessions, rows, reverse)


async def check_admission(sessions, case, reverse, scan):
    label, expected = case
    provider, kind = label.split("-", 1)
    if provider == "apple":
        await _apple_admission(sessions, kind)
    elif provider == "google":
        await _google_admission(sessions, kind)
    else:
        await _garmin_admission(sessions, kind, reverse)
    if provider != "garmin":
        await rank(sessions, reverse)
    async with sessions() as session:
        await scans(session, scan)
        configured = apple_settings("apple,garmin")
        selected = await selected_build_context(configured).build(session, DAY, "UTC")
        assert selected.selected["sleep_seconds"].value == expected
        assert selected.sleep.total_seconds == expected
        assert [row.value for row in selected.sleep.sessions] == (
            [] if expected is None else [expected]
        )


async def check_gap(sessions, gap, expected, reverse, scan):
    first = clock("01:00:00")
    second = first + timedelta(seconds=1, microseconds=gap)
    await add_projections(
        sessions,
        [
            projection("a", first, first + timedelta(seconds=1), source_record_id="hae:a:core"),
            projection("b", second, second + timedelta(seconds=2), source_record_id="hae:b:core"),
        ],
        reverse,
    )
    async with sessions() as session:
        await scans(session, scan)
        trace = ArchiveTrace()
        assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace) == {DAY: 3}
        [items] = trace.sleeps.values()
        assert [row.value for row in items] == expected


async def check_sleep_quantity_inference(sessions, units, quantity, micros):
    start = clock("01:00:00")
    [record] = records([point(start, None, value="Core", qty=quantity)], units)
    for precision in (6, 28):
        with localcontext() as context:
            context.prec = precision
            [(_, values)], reasons = prepare_record(record)
            assert not any(context.flags.values())
        assert not reasons
        assert values["end_time"] == start + timedelta(microseconds=micros)
    await ingest(sessions, record)
    for precision in (6, 28):
        trace = ArchiveTrace()
        with localcontext() as context:
            context.prec = precision
            async with sessions() as session:
                assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace) == {
                    DAY: micros / 1_000_000
                }
                selected = await selected_build_context(apple_settings()).build(session, DAY, "UTC")
            assert not any(context.flags.values())
        [item] = trace.sleeps[DAY, "HEALTH_KIT"]
        assert item.end == start + timedelta(microseconds=micros)
        assert selected.sleep.total_seconds == micros / 1_000_000
        assert selected.sleep.main_by is None


async def check_sleep_end_presence(sessions, case):
    from app.models.apple import AppleRawRecord
    from app.services.providers import apple_archive, apple_readers

    start, end = clock("01:00:00"), clock("04:00:00")
    fields = point(start, None, value="Core", qty=10800)
    if case != "omitted":
        fields["end"] = "2026-02-31T02:00:00Z"
    [record] = records([fields])
    if case == "historical":
        async with sessions.begin() as session:
            await apple_archive.write_records(session, [record])
            session.add(
                projection(
                    apple_record_key(record.channel, record.kind, record.key),
                    start,
                    end,
                    source_record_id="hae:historical:core",
                    duration_seconds=10800,
                )
            )
    else:
        await ingest(sessions, record)
    valid = case == "omitted"
    async with sessions() as session:
        values = await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE)
        bounds = await apple_readers.archive_bounds(session, "sleep", DAY, ZONE)
        member_ids = {
            (model.__tablename__, identifier): 0
            for model in (AppleRawRecord, SleepSession)
            for identifier in await session.scalars(select(model.id))
        }
        recovered = await apple_sleep.recover_apple_sleep(session, STOP, member_ids)
    projected = any(table == SleepSession.__tablename__ for table, _ in member_ids)
    assert projected is (case != "invalid")
    assert values == ({DAY: 10800} if valid else {})
    assert bounds.earliest == bounds.latest == (DAY if valid else None)
    assert [item.value for item in recovered] == ([10800] if valid else [])


async def check_apple_sleep_numeric_errors(sessions, case, expected):
    from app.services.providers import apple_readers

    start, end = clock("01:00:00"), clock("04:00:00")
    out_of_range = "-1e1000000"
    if case in ("revision", "unused-deep", "unused-awake"):
        await ingest(sessions, *records([night(start, end, totalSleep=3)], "hr"))
        fields = {
            "revision": {"core": 2, "deep": out_of_range},
            "unused-deep": {"totalSleep": 2, "deep": out_of_range},
            "unused-awake": {"totalSleep": 2, "awake": out_of_range},
        }[case]
        raw = records([night(clock("00:30:00"), end, **fields)], "hr")
    else:
        total, units = {
            "negative-exponent": ("-1e-9999999999999999999999", "s"),
            "underflow": ("1e-325", "hr"),
            "signed-zero": ("-0e-9999999999999999999999", "s"),
        }[case]
        raw = records([night(start, end, totalSleep=total, deep=60)], units)
    await ingest(sessions, *raw)
    async with sessions() as session:
        values = await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE)
        bounds = await apple_readers.archive_bounds(session, "sleep", DAY, ZONE)
        projections = (await session.scalars(select(SleepSession.duration_seconds))).all()
    assert values == ({} if expected is None else {DAY: expected})
    assert bounds.earliest == bounds.latest == (None if expected is None else DAY)
    assert (expected if expected is None else Decimal(expected)) in projections


async def check_apple_sleep_widening(sessions, reverse, replacement, monkeypatch):
    from app.models.apple import AppleRawRecord
    from app.services.readers import DailyInputBudget

    core = MIDNIGHT - timedelta(days=2) + timedelta(hours=19)
    awake = MIDNIGHT - timedelta(days=1)
    points = [
        point(core, core + timedelta(hours=4, minutes=30), value="Core"),
        point(awake, MIDNIGHT, value="Awake"),
    ]
    if replacement:
        points.append(point(clock("02:00:00"), clock("03:00:00"), value="Awake"))
    await ingest(sessions, *records(points))
    await rank(sessions, reverse)
    budget = DailyInputBudget(12, 50_000)
    trace = ArchiveTrace(budget=budget)
    async with sessions() as session:
        raw_core = await session.scalar(
            select(AppleRawRecord.id).where(AppleRawRecord.start_time == core)
        )
        raw_item = (AppleRawRecord.__tablename__, raw_core)
        await apple_sleep.preflight_sleep_days(session, MIDNIGHT, STOP, budget)
        assert raw_item not in budget.inputs
        add_stage = apple_sleep.AppleSleep.add_stage

        def charged(group, start, end, *, asleep):
            if asleep:
                assert raw_item in budget.inputs
            add_stage(group, start, end, asleep=asleep)

        with monkeypatch.context() as patch:
            patch.setattr(apple_sleep.AppleSleep, "add_stage", charged)
            assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace) == {
                DAY: 16200
            }
        recovered = await apple_sleep.recover_apple_sleep(session, STOP, budget.inputs)
    [item] = trace.sleeps[DAY, "HEALTH_KIT"]
    assert item.start == core and item.end == MIDNIGHT and item.value == 16200
    assert [(item.start, item.end, item.value) for item in recovered] == [(core, MIDNIGHT, 16200)]


async def check_apple_sleep_recovery_guard(sessions):
    from app.models.apple import AppleRawRecord
    from app.services.readers import DailyInputBudget

    start, end = clock("01:00:00"), clock("04:00:00")
    for quantity in (10800, 10900):
        await ingest(sessions, *records([point(start, end, value="Core", qty=quantity)]))
    async with sessions.begin() as session:
        session.add(
            projection(
                "unbound",
                clock("06:00:00"),
                clock("06:15:00"),
                source_record_id="hae:unbound:core",
                duration_seconds=900,
            )
        )
    budget = DailyInputBudget(12, 50_000)
    trace = ArchiveTrace(budget=budget)
    async with sessions() as session:
        await apple_sleep.preflight_sleep_days(session, MIDNIGHT, STOP, budget)
        assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE, trace=trace) == {
            DAY: 11700
        }
        raw_ids = (
            await session.scalars(select(AppleRawRecord.id).order_by(AppleRawRecord.id))
        ).all()
        assert len(raw_ids) == 2
        old, latest = [(AppleRawRecord.__tablename__, raw_id) for raw_id in raw_ids]
        assert old not in budget.inputs and latest in budget.inputs
        reduced = {key: size for key, size in budget.inputs.items() if key != latest}
        without_guard = await apple_sleep.recover_apple_sleep(session, STOP, reduced)
        admitted = await apple_sleep.recover_apple_sleep(session, STOP, budget.inputs)
    assert [item.value for item in without_guard] == [900]
    assert [item.value for item in admitted] == [10800, 900]
    assert admitted[0].exact_seconds == trace.sleeps[DAY, "HEALTH_KIT"][0].exact_seconds
    assert admitted[0].evidence.ids == trace.sleeps[DAY, "HEALTH_KIT"][0].evidence.ids
    assert admitted[0].evidence.ids[0].startswith("projection.apple.")


async def check_sleep_demo_recipe(sessions):
    from app.services.dashboard_views.sleep_sessions import SleepItem, assign_roles

    start, end = MIDNIGHT, MIDNIGHT + timedelta(seconds=16601)
    await add_projections(
        sessions,
        [
            projection(
                provider, start, end, provider=provider, duration_seconds=10800, awake_seconds=0
            )
            for provider in ("DEMO", "GARMIN")
        ],
        False,
    )
    async with sessions() as session:
        for provider, expected, exact, main_by in (
            ("DEMO", 10799.999999999998, None, None),
            ("GARMIN", 10800.0, Fraction(10800), "rule"),
        ):
            trace = ArchiveTrace()
            async with aclosing(
                garmin_sleep_values.iter_sleep_days(
                    session, MIDNIGHT, STOP, ZONE, provider, trace=trace
                )
            ) as days:
                assert [day async for day in days] == [(DAY, expected)]
            [item] = trace.sleeps[DAY, provider]
            assert (item.value, item.exact_seconds) == (expected, exact)
            assert item.assumptions == ("from_normalized_columns",)
            assert item.evidence.ids[0].startswith(f"projection.{provider.lower()}.")
            ranked = SleepItem(
                "test",
                provider,
                provider,
                start,
                end,
                item.value,
                item.assumptions,
                item.evidence.method_version,
                item.evidence.ids,
                exact_seconds=item.exact_seconds,
            )
            assert assign_roles([ranked], None).main_by == main_by
