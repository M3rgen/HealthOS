"""Synthetic retained documents and shared assertions for daily admission."""

import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from json import dumps, loads
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from derived_records import DAY, PHONE, T0, read, sleep, steps, store, streams, summary
from interpretation_records import call
from sqlalchemy import Text, cast, event, insert, literal, select, text, update

from app.core.normalization import payload_hash
from app.db.dialect import database
from app.models.health import SleepSession, Steps
from app.models.raw_seen import RawHealthDataSeen
from app.models.state import RawHealthData, RawJSON
from app.parsers.common import payload_for
from app.parsers.sleep import sleep_minutes_seconds
from app.services.interpretation import google_summary_values
from app.services.interpretation.canonical_daily import SELECTED_METHOD, scientific_admission
from app.services.interpretation.google_daily_readers import read_sleep
from app.services.interpretation.interpretation_inputs import PaidLoad, load_inputs
from app.services.readers import (
    ArchiveTrace,
    DailyInputBudget,
    DailyValue,
    DashboardSources,
    SummaryCapture,
    SummaryInputsChanged,
    daily_admission,
    daily_window,
    raw_reference,
)
from app.services.shared import CivilDateRange
from support.coverage_fixtures import coverage_of

REST = "daily-resting-heart-rate"
DATES = CivilDateRange(DAY, DAY, "UTC")
DIGITS = "9" * 5000
PROBE = "synthetic-operand"


async def _summary_rank_fixture(sessions):
    hrv = "daily-heart-rate-variability"
    tomorrow = DAY + timedelta(days=1)
    later = tomorrow + timedelta(days=1)
    # Sighting 2 opposes the byte key on the second day. A separate sighting
    # supersedes the timestamp stored with the payload.
    cases = [
        (11, REST, "a", DAY, DAY, 59, 1, False),
        (10, REST, "β", DAY, DAY, 61, 1, False),
        (12, REST, "b-zero", DAY, DAY, 0, 1, False),
        (13, REST, "c-quarantined", DAY, DAY, 62, 1, True),
        (14, hrv, "lone-remote", DAY, later, 31, 0, False),
        (15, REST, "physical-only", later, DAY, 64, 0, False),
        (16, REST, "z-oldest", tomorrow, tomorrow, 50, 0, False),
        (17, REST, "a-resighted", tomorrow, tomorrow, 80, 0, False),
        (19, REST, "refused-occurrence", later, tomorrow, 93, 0, False),
    ]
    cases.extend((100 + i, REST, f"m-{i:02}", tomorrow, tomorrow, 65, 1, False) for i in range(63))
    facts = []
    async with sessions.begin() as session:
        for number, kind, key, civil, physical, value, sighting, quarantined in reversed(cases):
            identifier = UUID(int=number)
            metric, fields = google_summary_values.SUMMARY_FIELDS[kind]
            record = summary(kind, key, civil, **{fields[0]: value})
            version = payload_hash(record)
            await session.execute(
                insert(RawHealthData).values(
                    id=identifier,
                    data_type=kind,
                    google_data_point_id=record["name"],
                    raw_json=record,
                    payload_hash=version,
                    source_start_time=T0 + (physical - DAY),
                    first_seen_at=T0,
                    last_seen_at=T0 + timedelta(seconds=sighting),
                    is_quarantined=quarantined,
                )
            )
            # The physical occurrence does not authorize the civil day.
            day = physical if number in {15, 19} else civil
            facts.append(
                (
                    day,
                    f"google.{metric}",
                    RawHealthData.__tablename__,
                    identifier,
                    kind,
                    civil,
                    version,
                )
            )
        await session.execute(
            insert(RawHealthDataSeen).values(
                raw_id=UUID(int=17), last_seen_at=T0 + timedelta(seconds=2)
            )
        )
    return tuple(facts)


class _SummaryRankCursor:
    def __init__(self, rows):
        self.rows = rows
        self.returned = []

    async def __aiter__(self):
        async for row in self.rows:
            self.returned.append(tuple(row))
            yield row

    async def close(self):
        await self.rows.close()


def _observe_summary_ranks(session, patch):
    cursors, compiled, statements, parsed = [], [], [], []
    stream = session.stream
    parser = google_summary_values.exact_json_loads

    async def observe(statement, *args, **kwargs):
        compiled.append(str(statement.compile(dialect=session.get_bind().dialect)))
        cursor = _SummaryRankCursor(await stream(statement, *args, **kwargs))
        cursors.append(cursor)
        return cursor

    def decode(body, **kwargs):
        parsed.append(body)
        return parser(body, **kwargs)

    def execute(_conn, _cursor, statement, params, _context, _many):
        statements.append((statement, params))

    patch.setattr(session, "stream", observe)
    patch.setattr(google_summary_values, "exact_json_loads", decode)
    return cursors, compiled, statements, parsed, execute


async def _read_rank_controls(session, batch_size):
    tomorrow = DAY + timedelta(days=1)
    decoder = google_summary_values.SummaryDecoder(batch_size, payload_for, DailyValue)
    budget = DailyInputBudget(128, 128 * 1024)
    capture = SummaryCapture(set())
    trace = ArchiveTrace(budget=budget, summary_capture=capture, decoded_summaries={})
    values = []
    for mode in ("full", "unbudgeted", "projected"):
        sources = DashboardSources(
            metrics=("resting_bpm", "hrv_ms"), project_google_summaries=mode == "projected"
        )
        values.append(
            [
                (day, metric, value.value)
                async for day, metric, value in google_summary_values.summary_candidates(
                    session,
                    DAY,
                    tomorrow + timedelta(days=1),
                    sources,
                    decoder=decoder,
                    trace=trace if mode == "full" else None,
                )
            ]
        )
    assert values[0] == values[1] == values[2]
    assert capture.complete and trace.decoded_summaries[DAY, "resting_bpm", "FITBIT"] == 2
    return values[0], capture, budget


def _summary_rank_oracle(reverse):
    tomorrow = DAY + timedelta(days=1)
    first = (10, 13, 12, 11, 14) if reverse else (11, 12, 13, 10, 14)
    middle = tuple(reversed(range(100, 163))) if reverse else tuple(range(100, 163))
    second = (16, *middle, 17)
    return {
        (day, UUID(int=number)): ordinal
        for day, ids in ((DAY, first), (tomorrow, second))
        for ordinal, number in enumerate(ids, 1)
    }


def _assert_summary_capture(values, capture, ranked, reverse):
    assert [row.id for row in capture.rows] == [
        identifier for _, identifier in ranked if identifier != UUID(int=13)
    ]
    assert [value for day, metric, value in values if (day, metric) == (DAY, "resting_bpm")] == (
        [61, 59] if reverse else [59, 61]
    )
    assert [
        row.id.int
        for row in sorted(capture.rows, key=lambda row: row.ordinal)
        if row.civil_day == DAY
    ] == [14, 11, 12, 10]
    assert {
        row.payload["beatsPerMinute"]
        for row in capture.rows
        if row.civil_day == DAY and row.data_type == REST and row.payload["beatsPerMinute"] > 0
    } == {59, 61}


async def _check_summary_rank_query(session, facts, observed, ranked, budget):
    cursors, compiled, statements, parsed, _ = observed
    ledger_before = budget.inputs.copy(), budget.member_rows(), budget.size
    cursors_before, sql_before, parses_before = len(cursors), len(statements), len(parsed)
    rank = getattr(google_summary_values, "paid_summary_ranks", None)
    assert callable(rank), "paid order must be observable without loading or parsing another body"
    with pytest.raises(SummaryInputsChanged):
        mismatched = (*facts[0][:-1], "0" * 64)
        await rank(session, (*facts, mismatched))
    assert len(statements) == sql_before
    try:
        result = await rank(session, (*facts, facts[0]))
    finally:
        assert all(
            identifier != UUID(int=18)
            for cursor in cursors[cursors_before:]
            for _, identifier in cursor.returned
        ), "the rank cursor returned an unpaid same-day rival"
    assert result == ranked
    assert len(cursors) == cursors_before + 1 and len(statements) == sql_before + 1
    assert cursors[-1].rows.closed
    assert cursors[-1].returned == [(str(day), identifier) for day, identifier in ranked]
    assert "raw_json" not in statements[-1][0].lower()
    assert "summary_days" not in compiled[-1].lower()
    assert len(parsed) == parses_before
    assert (budget.inputs, budget.member_rows(), budget.size) == ledger_before
    assert await rank(session, ()) == {}
    assert len(statements) == sql_before + 1
    return statements[-1]


async def _check_summary_rank_drift(session, facts, observed):
    cursors, _, statements, parsed, _ = observed
    before = len(statements), len(parsed)
    rank = google_summary_values.paid_summary_ranks
    first = facts[0]
    with pytest.raises(SummaryInputsChanged):
        await rank(session, ((first[0], "google.hrv_ms", *first[2:]),))
    with pytest.raises(SummaryInputsChanged):
        await rank(session, ((*first[:2], "other_table", *first[3:]),))
    assert (len(statements), len(parsed)) == before
    with pytest.raises(SummaryInputsChanged):
        await rank(session, ((*first[:-1], "0" * 64),))
    assert (len(statements), len(parsed)) == (before[0] + 1, before[1])
    assert cursors[-1].returned == [] and cursors[-1].rows.closed


async def _unpaid_rank_rival(session):
    record = summary(REST, "unpaid-rival", DAY, beatsPerMinute=99)
    await session.execute(
        insert(RawHealthData).values(
            id=UUID(int=18),
            data_type=REST,
            google_data_point_id=record["name"],
            raw_json=record,
            payload_hash=payload_hash(record),
            source_start_time=T0,
            first_seen_at=T0,
            last_seen_at=T0 - timedelta(seconds=1),
        )
    )


def _raw_scan_nodes(plan):
    if plan.get("Relation Name") == RawHealthData.__tablename__ and plan["Actual Loops"] > 0:
        yield plan["Node Type"]
    for subplan in plan.get("Plans", ()):
        yield from _raw_scan_nodes(subplan)


async def _assert_pg_rank_scan(session, statement, params, batch_size):
    connection = await session.connection()
    encoded = (
        await connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, params)
    ).scalar()
    explanation = loads(encoded) if isinstance(encoded, str) else encoded
    scans = set(_raw_scan_nodes(explanation[0]["Plan"]))
    expected = {"Seq Scan"} if batch_size == 1 else {"Index Scan", "Index Only Scan"}
    assert scans & expected, explanation


async def check_paid_summary_rank_shares_selected_order(sessions, monkeypatch, batch_size):
    facts = await _summary_rank_fixture(sessions)
    async with sessions() as session:
        engine = session.get_bind()
        pg = engine.dialect.name == "postgresql"
        if pg:
            if batch_size == 1:
                await session.execute(text("SET LOCAL enable_indexscan = off"))
                await session.execute(text("SET LOCAL enable_indexonlyscan = off"))
                await session.execute(text("SET LOCAL enable_bitmapscan = off"))
            else:
                await session.execute(text("SET LOCAL enable_seqscan = off"))
                await session.execute(text("SET LOCAL enable_bitmapscan = off"))
        science = await scientific_admission(session, DAY, "UTC", metrics={"resting_bpm"})
        [key] = list(science.streams)
        reduction = daily_admission.admission_for(science, key, "scientific")
        assert reduction.value is None and "conflicting_values" in reduction.reasons
        assert [term.operand for term in reduction.members] == [Decimal(59), Decimal(61)]
        observed = _observe_summary_ranks(session, monkeypatch)
        cursors, compiled, statements, _, execute = observed
        event.listen(engine, "before_cursor_execute", execute)
        try:
            values, capture, budget = await _read_rank_controls(session, batch_size)
            ranked = _summary_rank_oracle(False)
            _assert_summary_capture(values, capture, ranked, False)
            assert {(table, identifier, scope) for _, scope, table, identifier, *_ in facts} == {
                (table, UUID(identifier), scope)
                for table, identifier, _, scopes in budget.member_rows()
                for scope in scopes
            }
            assert len(cursors) == 3 and all(cursor.rows.closed for cursor in cursors)
            print("Existing summary SQL", sha256(repr((compiled, statements)).encode()).hexdigest())
            print("Existing summary column counts", [len(cursor.returned[0]) for cursor in cursors])
            print(
                "Existing summary body bytes",
                [
                    sum(
                        len(cell.encode())
                        for row in cursor.returned
                        for cell in row[1:stop]
                        if cell is not None
                    )
                    for cursor, stop in zip(cursors, (2, 2, -1), strict=True)
                ],
            )
            monkeypatch.setattr(
                google_summary_values, "_PAID_SUMMARY_BATCH", batch_size, raising=False
            )
            async with session.begin_nested() as trial:
                await _unpaid_rank_rival(session)
                statement, params = await _check_summary_rank_query(
                    session, facts, observed, ranked, budget
                )
                if pg:
                    await _assert_pg_rank_scan(session, statement, params, batch_size)
                await trial.rollback()
            native_order = google_summary_values._summary_order
            calls = []

            def reverse_order(session, raw, day_key):
                day, recency, _, identifier = native_order(session, raw, day_key)
                calls.append(raw)
                return (
                    day,
                    recency,
                    database(session).archive_order(raw.google_data_point_id).desc().nulls_last(),
                    identifier,
                )

            monkeypatch.setattr(google_summary_values, "_summary_order", reverse_order)
            values, capture, budget = await _read_rank_controls(session, batch_size)
            ranked = _summary_rank_oracle(True)
            _assert_summary_capture(values, capture, ranked, True)
            await _check_summary_rank_query(session, facts, observed, ranked, budget)
            assert calls == [RawHealthData] * 4
            await _check_summary_rank_drift(session, facts, observed)
            assert (
                await scientific_admission(session, DAY, "UTC", metrics={"resting_bpm"}) == science
            )
        finally:
            event.remove(engine, "before_cursor_execute", execute)


MIDNIGHT_FOLD_CASES = {
    # A rollback from 00:00 to 23:01 on the previous date: the Nov 1 window opens at the
    # first local midnight and still contains the repeated hour of Oct 31.
    "America/Goose_Bay": (date(2009, 11, 1), datetime(2009, 11, 1, 2, 58, tzinfo=UTC)),
    "America/St_Johns": (date(2009, 11, 1), datetime(2009, 11, 1, 2, 28, tzinfo=UTC)),
    # Ordinary zones: a 25-hour day with its fold inside the date, and plain UTC.
    "Europe/Brussels": (date(2026, 10, 25), datetime(2026, 10, 24, 21, 57, tzinfo=UTC)),
    "UTC": (DAY, T0 - timedelta(minutes=3)),
}


def _local_date_minutes(zone, day, left, minutes):
    """Independent oracle: whole UTC minutes of [left, left + n) whose local date is ``day``
    inside that date's civil window (one step per minute)."""
    start = datetime.combine(day, time(), zone).astimezone(UTC)
    stop = datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC)
    instants = (left + timedelta(minutes=offset) for offset in range(minutes))
    return sum(
        1
        for instant in instants
        if start <= instant < stop and instant.astimezone(zone).date() == day
    )


async def check_interval_shares_follow_the_local_date(sessions, timezone):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.google_daily_readers import read_steps
    from app.services.readers import CalendarRead

    zone = ZoneInfo(timezone)
    day, left = MIDNIGHT_FOLD_CASES[timezone]
    minute = timedelta(minutes=1)
    expected = _local_date_minutes(zone, day, left, 66)
    # Wake one hour after the first local midnight: inside the fold for the two rollback
    # zones (local date of the previous day), on ``day`` for the ordinary zones.
    wake = datetime.combine(day, time(), zone).astimezone(UTC) + timedelta(minutes=30)
    woke_on_day = wake.astimezone(zone).date() == day
    assert (expected, woke_on_day) == (
        (5, False) if timezone.startswith("America/") else (63, True)
    )
    await store(sessions, "steps", steps("fold", 66, left, left + 66 * minute))
    await store(
        sessions,
        "sleep",
        sleep("fold", wake - timedelta(hours=2), wake, summary={"minutesAsleep": 90}),
    )
    window = daily_window(day, 1, zone)
    async with sessions() as session:
        reads = {}
        await read_steps(
            session, window, reads, calendar=CalendarRead(day, zone, DashboardSources())
        )
        await read_sleep(session, window, zone, DashboardSources(), reads)
        projected = {
            metric: row[metric].value
            for read in reads.values()
            for current, row in read.days.items()
            if current == day
            for metric in row
        }
        book = await scientific_admission(
            session, day, timezone, metrics={"steps", "sleep_seconds"}
        )
        science = {
            key.metric: daily_admission.admission_for(book, key, "scientific").exact
            for key in book.streams
        }
        sleep_seconds = 5400 if woke_on_day else None
        assert projected == {"steps": expected} | ({"sleep_seconds": 5400} if woke_on_day else {})
        assert science.get("steps") == expected
        assert science.get("sleep_seconds") == sleep_seconds
        # The selected producer offers both readings of one record as one term.
        built = await selected_build_context().build(
            session, day, timezone, builder=daily_admission.AdmissionBuilder()
        )
    assert built.selected["steps"].value == expected
    assert built.selected["sleep_seconds"].value == sleep_seconds
    card = await read(sessions, day, timezone=timezone)
    assert card["days"][0]["state"] != "error"
    assert {row["metric"]: row["value"] for row in streams(card)} == {"steps": expected} | (
        {"sleep_seconds": sleep_seconds} if woke_on_day else {}
    )


async def check_midnight_rollback_day_window_misses_its_repeated_hour(sessions):
    """Known limitation: ``civil_window`` ends Oct 31 at the first local midnight of Nov 1,
    so a single-day read of Oct 31 misses the repeated hour that still has its date."""
    from app.services.interpretation.google_daily_readers import read_steps
    from app.services.readers import CalendarRead

    timezone = "America/Goose_Bay"
    zone = ZoneInfo(timezone)
    day, left = MIDNIGHT_FOLD_CASES[timezone]
    earlier = day - timedelta(days=1)
    await store(sessions, "steps", steps("fold", 66, left, left + timedelta(minutes=66)))
    instants = (left + timedelta(minutes=offset) for offset in range(66))
    expected = sum(1 for instant in instants if instant.astimezone(zone).date() == earlier)
    assert expected == 61
    async with sessions() as session:
        reads = {}
        await read_steps(
            session,
            daily_window(day, 2, zone),
            reads,
            calendar=CalendarRead(day, zone, DashboardSources()),
        )
    ranged = reads["FITBIT"].days[earlier]["steps"].value
    daily = [row["value"] for row in streams(await read(sessions, earlier, timezone=timezone))]
    # Only the one known pair (the range read correct, the single-day read 2) is the
    # expected failure signal; any other result fails or passes the strict marker.
    if (ranged, daily) == (61, [2.0]):
        raise KnownMidnightRollback(ranged, daily)
    assert (ranged, daily) == (expected, [expected])


class KnownMidnightRollback(AssertionError):
    """The known limitation's exact signal: (61, [2.0]) on America/Goose_Bay."""


async def check_diagnostic_method_cannot_veto_interval(sessions, family, mixed, third=False):
    """``third``: one more method whose only term is a diagnostic: never called mixed, never
    a vote, null with its own evidence alone."""
    hour = timedelta(hours=1)
    if family == "steps":
        kind, metric, expected = "steps", "steps", 3
        accepted = [steps("first", 1, T0, T0 + hour), steps("second", 2, T0 + hour, T0 + 2 * hour)]
        neighbor = steps("neighbor", 1 if mixed else -1, T0 + 2 * hour, T0 + 3 * hour)
        extra = steps("third", -1, T0 + 3 * hour, T0 + 4 * hour)
    else:
        kind, metric, expected = "sleep", "sleep_seconds", 7200
        accepted = [sleep("first", T0, T0 + 2 * hour, summary={"minutesAsleep": 120})]
        neighbor = sleep(
            "neighbor", T0 + 2 * hour, T0 + 3 * hour, summary={"minutesAsleep": 1 if mixed else -1}
        )
        extra = sleep("third", T0 + 3 * hour, T0 + 4 * hour, summary={"minutesAsleep": -1})
    for row in accepted:
        row[kind]["measurementMethod"] = "method-a"
    neighbor[kind]["measurementMethod"] = "method-b"
    extra[kind]["measurementMethod"] = "method-c"
    await store(sessions, kind, *accepted, neighbor, *((extra,) if third else ()))
    async with sessions() as session:
        book = await scientific_admission(session, DAY, "UTC", metrics={metric})
    [key] = list(book.streams)
    stream = book.streams[key]
    method_a = stream.members[0].key.method
    method_b = (
        stream.members[-1]
        if mixed
        else next(t for t in stream.diagnostics if "neighbor" in t.key.origin.record)
    ).key.method
    assert method_a != method_b
    first = daily_admission.admission_for(book, key, "scientific", method_a)
    second = daily_admission.admission_for(book, key, "scientific", method_b)
    assert [member.key.origin.record for member in first.members] == [
        row["name"] for row in accepted
    ]
    assert not first.diagnostics
    if mixed:
        for reduction in (first, second):
            assert reduction.value is None
            assert "mixed_interval_methods_not_aggregated" in reduction.reasons
        assert [member.key.origin.record for member in second.members] == [neighbor["name"]]
    else:
        assert first.value == expected
        assert "mixed_interval_methods_not_aggregated" not in first.reasons
        assert second.value is None and not second.members and second.reasons == ("no_value",)
        assert [term.key.origin.record for term in second.diagnostics] == [neighbor["name"]]
    if third:
        [third_term] = [t for t in stream.diagnostics if t.key.origin.record == extra["name"]]
        alone = daily_admission.admission_for(book, key, "scientific", third_term.key.method)
        assert third_term.key.method not in {method_a, method_b}
        assert alone.value is None and not alone.members and alone.reasons == ("no_value",)
    # The same partitions through the public default and streams reads (run 4c, S1.09).
    for args in ({}, {"basis": "streams"}):
        answer = await call(sessions, "baseline", metric=metric, **args)
        rows = [row for row in answer["summaries"] if row["date"] == str(DAY)]
        assert len(rows) == 2 + third, (args, answer)
        if third:
            own = third_term.key.origin.witness if args else extra["name"]
            [alone_row] = [
                row
                for row in rows
                if [e["record"] for e in row["evidence"] if e["date"] == str(DAY)] == [own]
            ]
            assert alone_row["value"] is None and "no_value" in alone_row["reason_codes"]
            assert "mixed_interval_methods_not_aggregated" not in alone_row["reason_codes"]
            rows.remove(alone_row)
        by_value = sorted(rows, key=lambda row: row["value"] is not None)
        if mixed:
            assert [row["value"] for row in rows] == [None, None]
            for row in rows:
                assert "mixed_interval_methods_not_aggregated" in row["reason_codes"]
        else:
            diagnostic, valid = by_value
            assert valid["value"] == expected, (args, valid)
            assert "mixed_interval_methods_not_aggregated" not in valid["reason_codes"]
            assert diagnostic["value"] is None and "no_value" in diagnostic["reason_codes"]
            assert "mixed_interval_methods_not_aggregated" not in diagnostic["reason_codes"]
            # Only its own evidence: the neighbour (its traced witness on streams).
            own = second.diagnostics[0].key.origin.witness if args else neighbor["name"]
            assert [e["record"] for e in diagnostic["evidence"] if e["date"] == str(DAY)] == [own]


async def check_missing_method_keeps_only_its_own_evidence(sessions, offset, breaks):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        summary(kind, "current", averagePercentage=95, measurementMethod="A"),
        summary(
            kind,
            "other",
            day=DAY + timedelta(days=offset),
            averagePercentage=None,
            measurementMethod="B",
        ),
    )
    result = await call(sessions, "baseline", metric="spo2", lookback_days=14)
    [measured] = [row for row in result["summaries"] if row["value"] == 95]
    assert measured["method_details"]["measurementMethod"] == "A"
    assert ("definition_or_method_break" in measured["reason_codes"]) is breaks
    assert [(row["record"], row["field"]) for row in measured["evidence"]] == [
        ("synthetic/daily-oxygen-saturation/current", "averagePercentage")
    ]
    if offset == 0:
        [missing] = [row for row in result["summaries"] if row["value"] is None]
        assert missing["method_details"]["measurementMethod"] == "B"
        assert [row["record"] for row in missing["evidence"]] == [
            "synthetic/daily-oxygen-saturation/other"
        ]


def retained_body(session, record, spelling):
    body = literal(dumps(record).replace(dumps(PROBE), spelling), Text)
    return cast(body, RawJSON) if database(session).raw_json_respells_numbers else body


async def retain(session, kind, record, spelling, start, end):
    return await session.scalar(
        insert(RawHealthData)
        .values(
            data_type=kind,
            google_data_point_id=record["name"],
            raw_json=retained_body(session, record, spelling),
            payload_hash=sha256(record["name"].encode()).hexdigest(),
            source_start_time=start,
            source_end_time=end,
            first_seen_at=start or T0,
            last_seen_at=start or T0,
        )
        .returning(RawHealthData.id)
    )


async def check_sleep_source_token_cannot_equal_text_object_or_null(sessions):
    lookalike = {
        "oversized_integer": payload_hash(
            ("int", ("device", "displayName"), sha256(DIGITS.encode()).hexdigest())
        )
    }
    start = T0 + timedelta(hours=1)
    end = start + timedelta(minutes=15)
    async with sessions.begin() as session:
        for index, spelling in enumerate([DIGITS, dumps(DIGITS), "null", dumps(lookalike)]):
            source = {"platform": "FITBIT", "device": {"displayName": PROBE, "model": "Synthetic"}}
            record = sleep(f"source-{index}", start, end, source)
            await retain(session, "sleep", record, spelling, start, end)
            session.add(
                SleepSession(google_data_point_id=record["name"], start_time=start, end_time=end)
            )
    coverage = coverage_of(await call(sessions, "coverage", data_type="sleep"), "sleep_seconds")
    assert len(coverage["source_regimes"]) == 4
    labels = sorted(
        (row["device"] for row in coverage["source_regimes"]), key=lambda label: label or ""
    )
    assert labels == [None, None, DIGITS, "Synthetic"]
    assert coverage["sampling"]["sample_count"] == 4
    assert (
        sorted(row["value"] for row in streams(await read(sessions), "sleep_seconds")) == [900] * 4
    )


def identity_record(name, value, location):
    source = {"platform": "FITBIT"}
    fields = {"beatsPerMinute": value}
    if location in {"measurementMethod", "dailyRestingHeartRateMetadata"}:
        fields[location] = {"extra": PROBE}
    elif location == "device":
        source["device"] = {"extra": PROBE}
    else:
        source[location] = PROBE
    return summary(REST, name, source=source, **fields)


async def check_bare_and_quoted_identity_do_not_merge(sessions, location):
    bare = identity_record("bare", 61, location)
    quoted = identity_record("quoted", 62, location)
    async with sessions.begin() as session:
        identifier = await retain(session, REST, bare, DIGITS, T0, T0)
        await retain(session, REST, quoted, dumps(DIGITS), T0, T0)
    async with sessions() as session:
        original = (await load_inputs(session, {REST}, dates=DATES)).fingerprint
    canonical = streams(await read(sessions), "resting_bpm")
    if location != "measurementMethod":
        assert sorted(row["value"] for row in canonical) == [61, 62]
    coverage = coverage_of(await call(sessions, "coverage", data_type=REST), "resting_bpm")
    expected = 1 if location in {"measurementMethod", "dailyRestingHeartRateMetadata"} else 2
    assert [row["record_count"] for row in coverage["source_regimes"]] == [2 // expected] * expected
    baseline = await call(sessions, "baseline", metric="resting_bpm")
    assert sorted(row["value"] for row in baseline["summaries"]) == [61, 62]
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == identifier)
            .values(raw_json=retained_body(session, bare, dumps(DIGITS)))
        )
    async with sessions() as session:
        assert (await load_inputs(session, {REST}, dates=DATES)).fingerprint != original


async def check_typed_metadata_never_leaks_into_public_json(sessions):
    async with sessions.begin() as session:
        for index, spelling in enumerate([DIGITS, dumps(DIGITS)]):
            source = {"platform": "FITBIT", "device": {"extra": PROBE}, "recordingMethod": PROBE}
            rest = summary(REST, str(index), source=source, beatsPerMinute=61 + index)
            await retain(session, REST, rest, spelling, T0, T0)
            step = steps(str(index), 20, source=source)
            step["steps"]["measurementMethod"] = {"extra": PROBE}
            await retain(session, "steps", step, spelling, T0, T0 + timedelta(hours=1))
    canonical = await read(sessions)
    cached = await read(sessions)
    assert cached == canonical
    baseline = await call(sessions, "baseline", metric="resting_bpm")
    coverage = await call(sessions, "coverage", data_type=REST)
    intraday = await call(sessions, "intraday", data_type="steps")
    daily = await call(sessions, "daily", metric="resting_bpm")
    for result in (canonical, cached, baseline, intraday, coverage, daily):
        body = dumps(result, allow_nan=False)
        assert "IntegerToken" not in body and "oversized_integer" not in body
    for result in (canonical, cached, daily["derived"]):
        found = {
            row["value"]: row["source_metadata"]["device"]["extra"]
            for row in streams(result, "resting_bpm")
        }
        assert found == {61: None, 62: DIGITS}
    assert {row["method_details"]["recordingMethod"] for row in baseline["summaries"]} == {
        None,
        DIGITS,
    }
    assert {
        row["method_details"]["measurementMethod"]["extra"] for row in intraday["summaries"]
    } == {None, DIGITS}
    assert daily["derived"]["detail"] == "full"


async def check_sleep_timeline_operand(sessions, field, spelling, reason):
    start, end = T0 + timedelta(hours=1), T0 + timedelta(hours=5)
    payload = {"duration": PROBE} if field == "duration" else {"summary": {"minutesAsleep": PROBE}}
    record = sleep("corrected", start, end, **payload)
    nap_start = end + timedelta(hours=1)
    nap = sleep("nap", nap_start, nap_start + timedelta(minutes=15))
    await store(sessions, "sleep", sleep("corrected", start, end), nap)
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id == record["name"])
            .values(raw_json=retained_body(session, record, spelling))
        )
    [stream] = streams(await read(sessions), "sleep_seconds")
    assert stream["value"] == 900
    assert [row["value"] for row in stream["observations"]] == [None, 900]
    timeline = stream["sleep"]
    assert reason in timeline["reason_codes"]
    timeline_field = "payload_period_seconds" if field == "duration" else "supplied_asleep_seconds"
    assert timeline["sessions"][0][timeline_field] is None
    coverage = coverage_of(await call(sessions, "coverage", data_type="sleep"), "sleep_seconds")
    assert coverage["sampling"]["sample_count"] == 1
    assert coverage["exclusions"]["invalid_shape"] == 1
    await _check_nap_witness(sessions, nap)
    if field == "minutesAsleep":
        async with sessions() as session:
            loaded = await load_inputs(session, {"sleep"}, dates=DATES)
        payload = next(
            row.raw_json["sleep"]
            for row in loaded.rows
            if row.google_data_point_id == record["name"]
        )
        with pytest.raises(InvalidOperation):
            sleep_minutes_seconds(payload["summary"]["minutesAsleep"])


async def _check_nap_witness(sessions, nap):
    zone = ZoneInfo("UTC")
    trace = ArchiveTrace()
    async with sessions() as session:
        await read_sleep(session, daily_window(DAY, 1, zone), zone, DashboardSources(), {}, trace)
        raw_id, digest = (
            await session.execute(
                select(RawHealthData.id, RawHealthData.payload_hash).where(
                    RawHealthData.google_data_point_id == nap["name"]
                )
            )
        ).one()
    [witness] = trace.sleeps[DAY, "FITBIT"]
    assert witness.value == 900
    assert witness.evidence.ids == (raw_reference("google", raw_id, digest),)


async def civil_rest(sessions, hours, *, name="civil", value=61):
    record = summary(REST, name, beatsPerMinute=value, measurementMethod="A")
    start = None if hours is None else T0 + timedelta(hours=hours)
    async with sessions.begin() as session:
        return await retain(session, REST, record, "null", start, start)


async def check_f1_preflight_build_and_replay_use_one_day(sessions, monkeypatch, hours, timezone):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.canonical_types import SelectedBuildRequest, bind_prepared_day

    identifier = await civil_rest(sessions, hours)
    assert [
        row["value"] for row in streams(await read(sessions, timezone=timezone), "resting_bpm")
    ] == [61]
    async with sessions() as session:
        context = selected_build_context()
        prepared = (
            (await context.prepare(session, (DAY,), timezone))[DAY] if timezone != "UTC" else None
        )
        request = SelectedBuildRequest(DAY, timezone, context.selection_key, prepared=prepared)
        with bind_prepared_day(session, request):
            built, observed = await _observed_selected_summary(
                session, context, monkeypatch, DAY, timezone
            )
    assert len(observed.parsed) == len(observed.deliveries) == 1
    arm, native_id, version, columns = observed.deliveries[0]
    assert arm == "display" and native_id == identifier and columns[0] == observed.parsed[0][0]
    assert observed.scientific[0][:2] == (native_id, version)
    assert observed.scientific[0][3] is observed.display[0]
    assert built.selected["resting_bpm"].value == 61
    assert "resting_bpm" not in built.missing_metrics
    assert "resting_bpm" not in built.selected_missing_metrics
    assert [str(identifier)] == [
        item[1] for item in built.input_members or () if "google.resting_bpm" in item[3]
    ]
    assert [(group.metric, group.value) for group in built.streams] == [("resting_bpm", 61)]
    if hours:
        physical = DAY + timedelta(hours=hours)
        async with sessions() as session:
            absent, observed = await _observed_selected_summary(
                session, context, monkeypatch, physical, timezone
            )
        assert observed.parsed == observed.scientific == observed.display == []
        assert len(observed.deliveries) == 1
        assert all(value is None for value in observed.deliveries[0][3])
        assert absent.selected["resting_bpm"].value is None
        assert absent.streams == []
        assert [item[1] for item in absent.input_members or ()] == [str(identifier)]


async def check_f1_two_day_credit_uses_one_identity(sessions, monkeypatch):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import interpretation_inputs
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_series import ScientificScope, scientific_range

    identifier = await civil_rest(sessions, 24)
    following = DAY + timedelta(days=1)
    context = selected_build_context()
    await build_range(sessions, DAY, following, "UTC", context=context, account_inputs=True)
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 1)
    async with sessions() as session:
        found = await scientific_range(
            session, DAY, following, "UTC", context=context, scope=ScientificScope(("resting_bpm",))
        )
        assert found["raw_ids"] == {identifier}
        assert not found["window_budget_refused"]
        assert [item["result"]["selected"]["resting_bpm"]["value"] for item in found["days"]] == [
            61,
            None,
        ]


async def check_f1_distant_id_reaches_both_fingerprints_and_device(sessions, hours):
    from derived_records import BAND, point

    from app.models.identity_tables import RawSourceDevice

    identifier = await civil_rest(sessions, hours)
    pulse = point("heart-rate", "outside", {"beatsPerMinute": 70})
    far = T0 + timedelta(days=10)
    async with sessions.begin() as session:
        pulse_id = await retain(session, "heart-rate", pulse, "null", far, far)
        session.add(
            RawSourceDevice(
                data_type=REST,
                fingerprint=payload_hash(BAND),
                device="c" * 64,
                decided_at=T0,
            )
        )
    kinds = {REST, "heart-rate"}
    async with sessions() as session:
        by_date = await load_inputs(session, kinds, dates=DATES)
        by_id = await load_inputs(session, kinds, dates=DATES, raw_ids={identifier})
        empty = await load_inputs(session, kinds, dates=DATES, raw_ids=set())
        explicit_pulse = await load_inputs(session, kinds, dates=DATES, raw_ids={pulse_id})
        assert [row.id for row in by_id.rows] == [identifier]
        assert [row.id for row in by_date.rows] == [identifier]
        assert [row.id for row in explicit_pulse.rows] == [pulse_id]
        assert not empty.rows
        assert by_date.fingerprint == by_id.fingerprint != empty.fingerprint
        assert by_id.source(REST, BAND, "fallback").startswith("cihaz-")
    for basis in ({}, {"basis": "streams"}, {"basis": "selected"}):
        result = await call(sessions, "baseline", metric="resting_bpm", **basis)
        assert [row["value"] for row in result["summaries"]] == [61]


async def check_f1_coverage_union_and_guard(sessions, monkeypatch):
    from app.google_health.data_types import REGISTRY
    from app.services.synchronization import retrieval_coverage
    from app.services.synchronization.coverage_types import Window

    physical = DAY + timedelta(days=3)
    await civil_rest(sessions, 72)
    zone = ZoneInfo("UTC")
    today = physical + timedelta(days=1)
    monkeypatch.setattr(retrieval_coverage, "MAX_RECORDS", 1)
    async with sessions() as session:
        for first, last, expected, invalid in (
            (DAY, DAY, {DAY}, 0),
            (physical, physical, set(), 1),
            (DAY, physical, {DAY}, 0),
        ):
            values, regimes, exclusions = await retrieval_coverage.presence(
                session, REGISTRY[REST], Window(first, last, today, zone)
            )
            assert values == expected
            assert [row["record_count"] for row in regimes] == ([1] if expected else [])
            assert exclusions["invalid_shape"] == invalid
    held = await civil_rest(sessions, None, name="excluded")
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData).where(RawHealthData.id == held).values(is_quarantined=True)
        )
    async with sessions() as session:
        with pytest.raises(retrieval_coverage.CoverageLimit, match="coverage_record_limit"):
            await retrieval_coverage.presence(
                session, REGISTRY[REST], Window(DAY, DAY, today, zone)
            )


async def check_f1_history_follows_version_edges(sessions, scenario):
    from app.services.dashboard_views.explanation_history import (
        HistoryWindow,
        google_versions,
        raw_witnesses,
    )
    from app.services.dashboard_views.explanation_metadata import Metadata
    from app.services.readers import InputEvidence

    earlier = DAY - timedelta(days=1)
    later = DAY + timedelta(days=1)
    transitions = {
        "same": (DAY, DAY),
        "crossed": (earlier, DAY, later),
        "missing": (earlier, "invalid", DAY),
    }[scenario]
    start = T0 + timedelta(days=3) if scenario == "same" else None
    originals = [
        summary(REST, "versioned", day, beatsPerMinute=60 + i)
        for i, day in enumerate(transitions)
        if day != "invalid"
    ]
    if scenario == "missing":
        bad = summary(REST, "versioned", beatsPerMinute=61)
        bad["dailyRestingHeartRate"]["date"] = "invalid"
        originals.insert(1, bad)
    async with sessions.begin() as session:
        identifier = await retain(session, REST, originals[0], "null", start, start)
        for record in originals[1:]:
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.id == identifier)
                .values(raw_json=record, payload_hash=payload_hash(record))
            )
    cell_day = DAY if scenario != "crossed" else later
    cell = cell_day, "resting_bpm"
    zone = ZoneInfo("UTC")
    scope = HistoryWindow(daily_window(cell_day, 1, zone), zone)
    meta = Metadata()
    digest = payload_hash(originals[-1])
    witnesses = raw_witnesses(
        {cell: InputEvidence.single("method", raw_reference("google", identifier, digest))},
        meta.budget,
    )
    async with sessions() as session:
        await google_versions(session, meta, witnesses, scope, {cell: "FITBIT"})
    facts = meta.timelines[cell].output() if cell in meta.timelines else ()
    assert [(event.relation, event.to_hash) for event in facts] == [("contributor", digest)]
    assert meta.partial_corrections == ({cell} if scenario == "missing" else set())


async def check_f1_package_range_contains_only_represented_civil_edges(sessions, hours):
    from app.core.config import Settings
    from app.services.dashboard_views import package_checks

    context = package_checks.PackageDayContext.from_settings(
        Settings(_env_file=None, app_env="test", healthos_sources="google"),
        T0 + timedelta(days=10),
    )
    identifier = await civil_rest(sessions, hours)
    async with sessions() as session:
        candidates = await package_checks._candidate_range(session, context, [])
        assert candidates is not None and (candidates.first, candidates.last) == (DAY, DAY)
        [row] = [row async for row in package_checks.iter_package_days(session, context)]
        assert row["resting_bpm"] == 61
        proof = row["sources"]["resting_bpm"]["selected"]
        assert proof["source"] == "FITBIT"
        assert proof["method"] == "google/resting_bpm/beatsPerMinute/1"
        assert proof["evidence_ids"] == [
            raw_reference(
                "google", identifier, sha256(summary(REST, "civil")["name"].encode()).hexdigest()
            )
        ]
    await store(
        sessions,
        REST,
        summary(REST, "outside", DAY - timedelta(days=2), beatsPerMinute=0),
        summary(REST, "last", DAY + timedelta(days=2), beatsPerMinute=63),
    )
    async with sessions() as session:
        days = [row async for row in package_checks.iter_package_days(session, context)]
    assert [(row["date"], row["resting_bpm"]) for row in days] == [
        (DAY.isoformat(), 61),
        ((DAY + timedelta(days=1)).isoformat(), None),
        ((DAY + timedelta(days=2)).isoformat(), 63),
    ]


async def check_f1_quarantine_dates_and_bytes(sessions):
    from app.core.plugin_evidence_codec import encode_json
    from app.services.dashboard_views.explanation_history import HistoryWindow, google_quarantine
    from app.services.dashboard_views.explanation_metadata import Metadata
    from app.services.readers import DailyInputBudget

    zone = ZoneInfo("UTC")
    identifiers = [
        await civil_rest(sessions, None, name="quarantined-null"),
        await civil_rest(sessions, 240, name="quarantined-remote"),
    ]
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id.in_(identifiers))
            .values(is_quarantined=True)
        )
    cell = DAY, "resting_bpm"
    scope = HistoryWindow(daily_window(DAY, 1, zone), zone)
    async with sessions() as session:
        facts = (
            await session.execute(
                select(
                    RawHealthData.id, RawHealthData.source_start_time, RawHealthData.source_end_time
                )
            )
        ).all()
        sizes = {
            identifier: len(
                encode_json(tuple(map(str, (identifier, REST, left, right, True, False, DAY))))
            )
            for identifier, left, right in facts
        }
        total = sum(sizes.values())
        meta = Metadata(DailyInputBudget(2, total))
        await google_quarantine(session, meta, scope)
        assert len(meta.timelines[cell].output() if cell in meta.timelines else ()) == 2
        assert meta.budget.inputs == {
            ("raw_health_data", (identifier,)): size for identifier, size in sizes.items()
        }
        await google_quarantine(session, meta, scope)
        assert meta.budget.size == total
        short = Metadata(DailyInputBudget(2, total - 1))
        await google_quarantine(session, short, scope)
        assert short.timelines == {} and short.budget.inputs == {}
        assert ("quarantine", cell) in short.refused


async def check_f1_civil_consumer_crossing(sessions, monkeypatch, hours, timezone):
    from derived_records import BAND, PHONE

    from app.core.plugin_evidence_codec import encode_json
    from app.models.raw_seen import RawHealthDataSeen
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import google_daily_readers

    first = await civil_rest(sessions, hours, name="a", value=61)
    second = await civil_rest(sessions, hours, name="b", value=59)
    sample = T0 + timedelta(hours=hours or 0) if hours is not None else None
    relay = summary(REST, "relay", source=PHONE, beatsPerMinute=62)
    async with sessions.begin() as session:
        await retain(session, REST, relay, "null", sample, sample)
    await store(sessions, "steps", steps(count=13))
    await store(
        sessions,
        "daily-oxygen-saturation",
        summary("daily-oxygen-saturation", "aliases", averagePercentage=0, percentage=97),
    )
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    zone = ZoneInfo(timezone)
    dates = CivilDateRange(DAY, DAY, timezone)
    window = daily_window(DAY, 1, zone)
    context = selected_build_context()
    async with sessions() as session:
        raw = await load_inputs(session, {REST}, dates=dates)
        assert len(raw.rows) == 3
        assert {row.google_data_point_id for row in raw.rows} == {
            summary(REST, name)["name"] for name in ("a", "b", "relay")
        }
        bounds = await google_daily_readers.archive_bounds(session, "heart", DAY, zone)
        assert bounds.earliest == bounds.latest == DAY
    for rank, (winner, value) in enumerate(((second, 59), (first, 61), (second, 59))):
        if rank:
            async with sessions.begin() as session:
                session.add(
                    RawHealthDataSeen(raw_id=winner, last_seen_at=T0 + timedelta(days=rank + 11))
                )
        async with sessions() as session:
            built = await context.build(session, DAY, timezone)
            chosen = built.selected["resting_bpm"]
            assert chosen.value == value
            assert chosen.selected.source == "FITBIT"
            assert chosen.method_version == "google/resting_bpm/beatsPerMinute/1"
            reference = raw_reference(
                "google",
                winner,
                sha256(summary(REST, "a" if winner == first else "b")["name"].encode()).hexdigest(),
            )
            assert chosen.evidence.ids == (reference,)
            assert (
                chosen.evidence.digest == sha256(encode_json(["set", 1, [reference]])).hexdigest()
            )
            assert [(alt.source, alt.value) for alt in chosen.alternatives] == [("HEALTH_KIT", 62)]
            assert built.selected["steps"].value == 13
            assert built.selected["spo2"].method_version == "google/spo2/percentage/1"
            for projected in (False, True):
                trace = ArchiveTrace(decoded_summaries={})
                reads = {}
                await google_daily_readers.read_summaries(
                    session,
                    window,
                    DashboardSources(metrics=("resting_bpm",), project_google_summaries=projected),
                    reads,
                    trace,
                )
                assert trace.decoded_summaries == {
                    (DAY, "resting_bpm", "FITBIT"): 2,
                    (DAY, "resting_bpm", "HEALTH_KIT"): 1,
                }
                assert reads["FITBIT"].days[DAY]["resting_bpm"].value == value
    scientific = streams(await read(sessions, timezone=timezone), "resting_bpm")
    assert len(scientific) == 2
    values = {row["source_metadata"]["platform"]: row["value"] for row in scientific}
    assert values == {BAND["platform"]: None, PHONE["platform"]: 62}


async def check_civil_key_agrees_for_current_alias_and_version(sessions, spelling, expected):
    from sqlalchemy.orm import aliased

    from app.core.records import RecordType
    from app.models.raw_versions import RawHealthDataVersion
    from app.services.interpretation.google_summary_values import google_summary_key

    spec = RecordType(REST)
    async with sessions.begin() as session:
        for index, key in enumerate(dict.fromkeys((spec.json_key, spec.payload_key, REST))):
            record = summary(REST, f"key-{index}")
            record.pop(spec.json_key)
            record[key] = {"date": {"year": 2026, "month": 9, "day": PROBE}, "beatsPerMinute": 61}
            identifier = await retain(session, REST, record, spelling, None, None)
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.id == identifier)
                .values(payload_hash=str(index) * 64)
            )
    async with sessions() as session:
        current, previous = RawHealthData, RawHealthDataVersion
        alias = aliased(current)
        values = (
            await session.execute(
                select(
                    google_summary_key(session, current, (REST,)),
                    google_summary_key(session, alias, (REST,)),
                    google_summary_key(session, previous, (REST,)),
                )
                .select_from(current)
                .join(previous, previous.raw_id == current.id)
                .join(alias, alias.id == current.id)
            )
        ).all()
    assert values == [(expected, expected, expected)] * len(
        dict.fromkeys((spec.json_key, spec.payload_key, REST))
    )


async def check_f1_supersession_dates(sessions):
    from app.models.identity_tables import RawHealthDataSupersession
    from app.services.dashboard_views.explanation_history import (
        HistoryWindow,
        google_supersessions,
        raw_witnesses,
    )
    from app.services.dashboard_views.explanation_metadata import Metadata
    from app.services.readers import InputEvidence

    zone = ZoneInfo("UTC")
    cell = DAY, "resting_bpm"
    current = await civil_rest(sessions, None, name="current")
    digest = sha256(summary(REST, "current")["name"].encode()).hexdigest()
    included = await civil_rest(sessions, 72, name="previous")
    outside = summary(REST, "outside", DAY - timedelta(days=1), beatsPerMinute=59)
    physical = T0 + timedelta(days=3)
    async with sessions.begin() as session:
        excluded = await retain(session, REST, outside, "null", physical, physical)
        for identifier, name in (
            (included, summary(REST, "previous")["name"]),
            (excluded, outside["name"]),
        ):
            session.add(
                RawHealthDataSupersession(
                    old_raw_id=identifier,
                    new_raw_id=current,
                    data_type=REST,
                    old_google_data_point_id=name,
                    new_google_data_point_id=summary(REST, "current")["name"],
                    reason="duplicate",
                    old_fingerprint="a" * 64,
                    new_fingerprint="a" * 64,
                    same_reading=True,
                    new_payload_hash=digest,
                )
            )
    scope = HistoryWindow(daily_window(DAY, 1, zone), zone)
    meta = Metadata()
    witnesses = raw_witnesses(
        {cell: InputEvidence.single("method", raw_reference("google", current, digest))},
        meta.budget,
    )
    async with sessions() as session:
        await google_supersessions(session, meta, witnesses, scope, {cell: "FITBIT"})
    entries = meta.timelines[cell].entries if cell in meta.timelines else {}
    assert [(key[-1], fact.kind, fact.relation) for key, fact in entries.items()] == [
        (str(included), "superseded", "related_record")
    ]


F1_SIGNATURE_READS = ("streams", "default", "selected", "sleep", "displayed", "dashboard")


async def check_f1_both_signature_reads_use_same_ids(sessions, monkeypatch, read):
    """Every derived consumer reads its signature twice from one plan: the paid IDs, then
    the verifying read of the same snapshot; a second-read drift refuses the answer."""
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import dashboard_baseline, health_interpretation

    identifier = await civil_rest(sessions, None)
    observed = []

    async def fingerprint(*args, **kwargs):
        observed.append(kwargs.get("raw_ids"))
        inputs = await load_inputs(*args, **kwargs)
        if len(observed) == 2:
            inputs.fingerprint = "simulated second-read drift"
        return inputs

    if read in {"displayed", "dashboard"}:
        context = selected_build_context()
        displayed = dashboard_baseline.DisplayedSelection(
            context.selection_key,
            {"resting_bpm": dashboard_baseline.DisplayedSource(source="FITBIT", provider="GOOGLE")},
        )
        await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", context=context)
        monkeypatch.setattr(dashboard_baseline, "load_inputs", fingerprint)
        async with sessions() as session:
            result = await dashboard_baseline.dashboard_baseline(
                session,
                DAY,
                "UTC",
                context=context,
                displayed=displayed if read == "displayed" else None,
            )
        assert (result["refusal"], result["rows"]) == ("inputs_changed_retry", [])
    else:
        monkeypatch.setattr(health_interpretation, "load_inputs", fingerprint)
        action = "sleep" if read == "sleep" else "baseline"
        basis = {"streams": "streams", "selected": "selected", "sleep": "selected"}.get(read)
        arguments = {"basis": basis} if basis else {}
        if action == "baseline":
            arguments["metric"] = "resting_bpm"
        result = await call(sessions, action, **arguments)
        assert result["code"] == "inputs_changed_retry" and "summaries" not in result, result
    # Both signature reads name the same frozen paid set of one plan; the second is the
    # verifying read of the same snapshot (run 4c, S2.06).
    first, second = observed
    assert isinstance(first, PaidLoad) and isinstance(second, PaidLoad)
    assert first.plan is second.plan and (first.verify, second.verify) == (False, True)
    # The sleep action plans sleep only: the resting input is no part of its window.
    assert set(first.plan.paid_raw_ids()) == (set() if read == "sleep" else {identifier})


async def check_civil_coverage_record_ceiling(sessions, monkeypatch):
    from sqlalchemy import String

    from app.google_health.data_types import REGISTRY
    from app.services.synchronization import coverage_raw, retrieval_coverage
    from app.services.synchronization.coverage_types import Window

    await civil_rest(sessions, None)
    raw = RawHealthData.__table__
    document = summary(REST, "quarantined", beatsPerMinute=0)
    # Store discordant rows the same way on either engine, without sending a large bind matrix.
    ranks = select(literal(1).label("rank")).cte(recursive=True)
    ranks = ranks.union_all(select(ranks.c.rank + 1).where(ranks.c.rank < 99_999))
    encoded = literal("a" * 26) + cast(ranks.c.rank + 100_000, String)
    async with sessions.begin() as session:
        dialect = database(session)
        ids = dialect.archive_uuid(encoded) if dialect.raw_json_respells_numbers else encoded
        await session.execute(
            raw.insert().from_select(
                (
                    "id",
                    "data_type",
                    "google_data_point_id",
                    "raw_json",
                    "payload_hash",
                    "first_seen_at",
                    "last_seen_at",
                    "is_quarantined",
                ),
                select(
                    ids,
                    literal(REST),
                    literal("quarantined-") + cast(ranks.c.rank, String),
                    literal(document, RawJSON),
                    literal(payload_hash(document)),
                    literal(T0),
                    literal(T0),
                    literal(True),
                ),
                include_defaults=False,
            )
        )
    window = Window(DAY, DAY, DAY + timedelta(days=1), ZoneInfo("UTC"))
    decoded = []
    original = coverage_raw.exact_json_loads

    def track_decode(*args, **kwargs):
        decoded.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(coverage_raw, "exact_json_loads", track_decode)
    async with sessions() as session:
        days, _, exclusions = await retrieval_coverage.presence(session, REGISTRY[REST], window)
        assert days == {DAY}
        assert exclusions["quarantined"] == 99_999
        assert decoded == [True]
    await civil_rest(sessions, None, name="candidate-over-cap")
    async with sessions() as session:
        with pytest.raises(retrieval_coverage.CoverageLimit, match="coverage_record_limit"):
            await retrieval_coverage.presence(session, REGISTRY[REST], window)
    assert decoded == [True]


async def check_step_packet_sweep_and_hours_share_day_gate(sessions, monkeypatch, scenario):
    from datetime import UTC, date, datetime

    from test_google_step_packet_reads import as_plain, packet_store

    from app.services.interpretation.google_daily_readers import _step_days, read_steps
    from app.services.interpretation.google_step_packets import packed_steps
    from app.services.readers import CalendarRead
    from app.services.synchronization.coverage_reading import google_streams
    from app.services.synchronization.coverage_types import Metric, Window

    hour = timedelta(hours=1)
    zone = ZoneInfo("UTC")
    day = DAY
    if scenario == "tiny":
        document = steps("tiny", "5e-324", T0 - 3 * hour, T0 + hour)
        expected = {}
    elif scenario == "full":
        document = steps("full", "5e-324", T0, T0 + timedelta(days=1))
        expected = {}
    elif scenario == "zero":
        document = steps("zero", "-0", T0, T0 + hour)
        expected = {0: 0.0}
    else:
        day = date(2026, 10, 25)
        zone = ZoneInfo("Europe/Brussels")
        start = datetime(2026, 10, 25, tzinfo=UTC)
        document = steps("repeated", 20, start, start + 2 * hour)
        expected = {2: 20.0}
    await store(sessions, "steps", document)
    calendar = CalendarRead(day, zone, DashboardSources(metrics=("steps",)))
    window = daily_window(day, 1, zone)
    packet_store(monkeypatch, [document], [])
    async with sessions() as session:
        raw, packed = {}, {}
        await read_steps(session, window, raw, calendar=calendar)
        assert await packed_steps(session, window, packed, calendar)
        assert as_plain(raw) == as_plain(packed)
        read = raw.get("FITBIT")
        assert (read.step_hours if read and read.step_hours else [None] * 24) == [
            expected.get(hour) for hour in range(24)
        ]
        value = read.days.get(day, {}).get("steps") if read is not None else None
        assert (value.value if value is not None else None) == (
            None if scenario == "tiny" else sum(expected.values())
        )
        swept = {date_: cell.value async for date_, cell in _step_days(session, day, zone)}
        assert (day in swept) is (scenario != "tiny")
        coverage, invalid = await google_streams(
            session,
            Metric("steps", "steps", "steps"),
            Window(day, day, day + timedelta(days=1), zone),
        )
        assert invalid == (1 if scenario == "tiny" else 0)
        assert set().union(*(stream.days for stream in coverage.values())) == (
            set() if scenario == "tiny" else {day}
        )


async def check_intraday_members_gate_stats_and_support(sessions, scenario):
    from app.services.interpretation.archive_query import ArchiveQuery
    from app.services.interpretation.interpretation_intraday import intraday_summaries
    from app.services.readers import daily_admission as boundary

    hour = timedelta(hours=1)
    if scenario == "tiny":
        documents = [
            steps("tiny", "5e-324", T0 - 3 * hour, T0 + hour),
            steps("valid", 20, T0, T0 + hour),
        ]
        expected = [None, 20]
        supported = 3600
    else:
        documents = [steps("overflow", "1e308", T0, T0 + timedelta(microseconds=1))]
        expected = [1e308]
        supported = 0
        if scenario == "beside-zero":
            # An hour of sound zero beside the unrepresentable rate: one sample of 0.
            documents.append(steps("zero", 0, T0 + 2 * hour, T0 + 3 * hour))
            expected = [1e308, 0]
            supported = 3600
    await store(sessions, "steps", *documents)
    [row] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    assert [item["value"] for item in row["evidence"]] == expected
    assert row["supported_seconds"] == supported and row["conflict_seconds"] == 0
    samples = 1 if scenario in {"tiny", "beside-zero"} else 0
    assert row["statistics"]["count"] == samples, row["statistics"]
    assert ("numeric_overflow:interval_rate" in row["reason_codes"]) is (scenario != "tiny")
    if scenario == "beside-zero":
        assert (row["gap_seconds"], row["time_weighted_mean"]) == (82800, 0)
        assert row["statistics"]["median"] == 0
    builder = boundary.AdmissionBuilder()
    query = ArchiveQuery(
        action="intraday", data_type="steps", start_date=str(DAY), end_date=str(DAY), timezone="UTC"
    )
    async with sessions() as session:
        inputs = await load_inputs(session, {"steps"}, dates=DATES)
    intraday_summaries(inputs, query, max_summaries=1, builder=builder)
    book = builder.seal()
    [stream] = list(book.streams)
    admission = boundary.admission_for(book, stream, "intraday")
    assert len(admission.members) == samples
    assert len(admission.diagnostics) == 1


async def check_sleep_measure_precedes_accumulator_and_timeline(sessions):
    end = T0 + timedelta(hours=1)
    quarter = T0 + timedelta(hours=2)
    a = timedelta(milliseconds=100)
    b = timedelta(milliseconds=300)

    def deep(start, end):
        return {"stage": "deep", "startTime": start.isoformat(), "endTime": end.isoformat()}

    await store(
        sessions,
        "sleep",
        sleep("zero", T0, end, summary={"minutesAsleep": 0}, stages=[deep(T0, T0 + a)]),
        sleep("rejected", T0, end, summary={"minutesAsleep": -1}, stages=[deep(T0, T0 + b)]),
        sleep(
            "nap",
            quarter,
            quarter + timedelta(minutes=15),
            summary={"minutesAsleep": 15},
            stages=[deep(quarter, quarter + b - a)],
        ),
    )
    [stream] = streams(await read(sessions), "sleep_seconds")
    assert stream["value"] == 900
    assert sorted(row["value"] for row in stream["observations"] if row["value"] is not None) == [
        0,
        900,
    ]
    assert sum(row["value"] is None for row in stream["observations"]) == 1
    assert "conflicting_session_totals" not in stream["uncertainties"]
    assert stream["sleep"]["stage_total_differences_seconds"]["deep"] == 0


async def check_scalar_votes_and_display_field_are_independent(sessions):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import canonical_daily, google_daily_readers
    from app.services.readers import daily_admission as boundary

    hrv, oxygen = "daily-heart-rate-variability", "daily-oxygen-saturation"
    long = "rootMeanSquareOfSuccessiveDifferencesMilliseconds"
    await store(
        sessions,
        hrv,
        summary(hrv, "zero", **{long: 0, "rmssd": 31}),
        summary(hrv, "conflict", day=DAY + timedelta(days=1), **{long: 30, "rmssd": 31}),
        summary(hrv, "invalid", source=PHONE, **{long: 0}),
    )
    await store(sessions, oxygen, summary(oxygen, "alias", averagePercentage=-1, percentage=97))
    make_book = getattr(canonical_daily, "scientific_admission", None)
    assert make_book is not None, "canonical scalar decisions are missing from the admission book"
    zone = ZoneInfo("UTC")
    async with sessions() as session:
        book = await make_book(session, DAY, "UTC", metrics=("hrv_ms", "spo2"))
        [valid] = [
            row
            for (key, _, method), row in book.reductions.items()
            if key.metric == "hrv_ms" and row.value == 31 and row.diagnostics and method is None
        ]
        assert [member.key.field for member in valid.members] == ["rmssd"]
        assert valid.diagnostics[0].reasons == (f"zero_measurement:{long}",)
        [oxygen_term] = {
            member.key.field
            for stream in book.streams.values()
            if stream.key.metric == "spo2"
            for member in stream.members
        }
        assert oxygen_term == "percentage"
        next_day = DAY + timedelta(days=1)
        book = await make_book(session, next_day, "UTC", metrics=("hrv_ms",))
        [key] = list(book.streams)
        decision = boundary.admission_for(book, key, "scientific")
        assert [member.operand for member in decision.members] == [Decimal(30), Decimal(31)]
        assert decision.value is None and decision.reasons == ("conflicting_values",)
        for day, expected in ((DAY, 31), (next_day, 30)):
            reads = {}
            trace = ArchiveTrace(decoded_summaries={})
            await google_daily_readers.read_summaries(
                session,
                daily_window(day, 1, zone),
                DashboardSources(metrics=("hrv_ms",)),
                reads,
                trace,
            )
            assert reads["FITBIT"].days[day]["hrv_ms"].value == expected
            assert trace.decoded_summaries == {(day, "hrv_ms", "FITBIT"): 1}
        builder = boundary.AdmissionBuilder()
        built = await selected_build_context().build(session, next_day, "UTC", builder=builder)
        book = builder.seal()
        cell = book.winners.get((next_day, "hrv_ms"))
        assert cell is not None, "Google display field did not become a projected decision"
        selected = boundary.admission_for(book, cell, "selected")
        assert selected.exact == Decimal(30)
        assert [term.key.field for term in selected.members] == [long]
        assert selected.witnesses == built.selected["hrv_ms"].evidence.ids
        assert "hrv_ms" in built.missing_metrics
        assert "hrv_ms" not in built.selected_missing_metrics


async def check_apple_projection_carries_exact_aggregate_and_sessions(sessions):
    from fractions import Fraction

    from apple_norm_records import quantity
    from test_apple_readers import ingest

    from app.services.providers import apple_readers
    from app.services.readers import daily_admission as boundary

    at = T0 + timedelta(hours=8)
    await ingest(
        sessions,
        quantity("RestingHeartRate", 0, "count/min", at),
        quantity("RestingHeartRate", 58, "count/min", at),
        quantity("HeartRateVariabilitySDNN", 30, "ms", at),
        quantity("HeartRateVariabilitySDNN", 31, "ms", at + timedelta(minutes=1)),
        quantity("StepCount", "10.25", "count", at, at + timedelta(minutes=10)),
        quantity(
            "StepCount",
            "2.5",
            "count",
            at + timedelta(minutes=10),
            at + timedelta(minutes=20),
            source="Synthetic phone",
        ),
    )
    from support.daily_validity_sleep import add_projections, projection

    start, stop = T0 + timedelta(hours=1), T0 + timedelta(hours=4)
    await add_projections(
        sessions,
        [
            projection("x", start, stop, source_record_id="hae:x:night", duration_seconds=10800),
            projection("y", start, stop, source_record_id="hae:y:night", duration_seconds=14400),
        ],
        False,
    )
    trace = ArchiveTrace(builder=boundary.AdmissionBuilder(), daily_sleep_ids={})
    zone = ZoneInfo("UTC")
    async with sessions() as session:
        days, _ = await apple_readers.daily_values(
            session,
            daily_window(DAY, 1, zone),
            zone,
            ("resting_bpm", "hrv_ms", "sleep_seconds", "steps"),
            trace=trace,
        )
    assert days[DAY] == {"resting_bpm": 58, "hrv_ms": 30.5, "sleep_seconds": 10800, "steps": 13}
    book = trace.builder.seal()
    cells = {key.metric: key for key in book.cells}
    assert set(cells) == set(days[DAY]), "Apple adapter did not retain its native cell decisions"
    rest = boundary.admission_for(book, cells["resting_bpm"], "projected")
    assert [member.operand for member in rest.members] == [Fraction(58)]
    assert len(rest.witnesses) == 1
    hrv = boundary.admission_for(book, cells["hrv_ms"], "projected")
    assert cells["hrv_ms"].definition == "SDNN" and hrv.exact == Fraction(61, 2)
    assert len(hrv.members) == 1 and len(hrv.witnesses) == 2
    steps_decision = boundary.admission_for(book, cells["steps"], "projected")
    assert steps_decision.exact == Fraction(51, 4) and steps_decision.value == 13
    assert len(steps_decision.members) == 1 and len(steps_decision.witnesses) == 2
    sleep = boundary.admission_for(book, cells["sleep_seconds"], "projected")
    assert sleep.exact == Fraction(10800)
    assert [member.operand for member in sleep.members] == [Fraction(10800)] * 2
    assert [member.span for member in sleep.members] == [(start, stop)] * 2


async def check_tiny_day_share_has_one_witness_on_every_basis(sessions):
    from app.core.plugin_evidence_codec import evidence_for
    from app.services.dashboard_views import selected_build_context
    from app.services.readers import daily_admission as boundary

    stop = T0 + timedelta(hours=1)
    await store(
        sessions,
        "steps",
        steps("tiny-book", "5e-324", T0 - timedelta(hours=3), stop),
        steps("valid-book", 20, T0, stop),
    )
    builder = boundary.AdmissionBuilder()
    build = selected_build_context().build
    async with sessions() as session:
        built = await build(session, DAY, "UTC", builder=builder)
        raw = await session.scalar(
            select(RawHealthData).where(RawHealthData.google_data_point_id.endswith("/valid-book"))
        )
    proof = raw_reference("google", raw.id, raw.payload_hash)
    book = builder.seal()
    [stream] = [row for key, row in book.streams.items() if key.metric == "steps"]
    scientific = boundary.admission_for(book, stream.key, "scientific")
    winner = book.winners.get((DAY, "steps"))
    assert winner is not None, "the admitted step has no selected cell"
    chosen = boundary.admission_for(book, winner, "selected")
    [diagnostic] = scientific.diagnostics
    assert diagnostic.observation["value"] is None
    assert diagnostic.reasons == ("numeric_overflow:interval_allocation",)
    assert scientific.value == chosen.value == 20
    assert not scientific.reasons and not chosen.reasons
    assert scientific.witnesses == chosen.witnesses == (proof,)
    assert chosen.members[0].projected == chosen.members[0].selected == book.winners[DAY, "steps"]
    assert evidence_for(chosen.witnesses) == built.selected["steps"].evidence
    wire = dumps(built.model_dump(mode="json", exclude_unset=True))
    assert not any(name in wire for name in ('"builder"', '"origin"', '"operand"', '"reductions"'))


async def check_garmin_branch_owns_term_and_validator_links(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest
    from test_daily_validity_consumers import add_garmin_rest
    from test_garmin_normalize import garmin_sleep

    from app.models.garmin import GarminRawRecord
    from app.models.health import SleepSession
    from app.services.dashboard_views import selected_build_context
    from app.services.providers.garmin_normalize import build_rows, write_rows
    from app.services.readers import daily_admission as boundary
    from support.daily_validity_sleep import apple_settings

    await add_garmin_rest(sessions, DAY, 57)
    following = DAY + timedelta(days=1)
    await add_garmin_rest(sessions, following, 57, bind_backup=False)
    await ingest(
        sessions,
        quantity("RestingHeartRate", 58, "count/min", T0 + timedelta(hours=8)),
        quantity("RestingHeartRate", 58, "count/min", T0 + timedelta(hours=32)),
    )
    body = garmin_sleep(DAY)
    midnight_ms = int(T0.timestamp()) * 1_000
    body["sleepStartTimestampGMT"] = midnight_ms - 2 * 3_600_000
    body["sleepEndTimestampGMT"] = midnight_ms + 6 * 3_600_000
    rows, _ = build_rows({"sleep": {str(DAY): body}}, DAY, DAY, "Synthetic")
    async with sessions.begin() as session:
        await write_rows(session, SleepSession, rows[SleepSession])
        session.add(
            GarminRawRecord(
                kind="sleep",
                key=str(DAY),
                body=body,
                body_sha256=payload_hash(body),
                first_seen_at=T0,
            )
        )
    builder = boundary.AdmissionBuilder()
    build = selected_build_context(apple_settings()).build
    async with sessions() as session:
        today = await build(session, DAY, "UTC", builder=builder)
        next_day = await build(session, following, "UTC", builder=builder)
    assert today.selected["resting_bpm"].value == 57
    assert [alt.value for alt in today.selected["resting_bpm"].alternatives] == [58]
    assert next_day.selected["resting_bpm"].value == 58
    book = builder.seal()
    [garmin] = [
        cell for cell in book.cells if cell.provider == "GARMIN" and cell.metric == "resting_bpm"
    ]
    result = boundary.admission_for(book, garmin, "selected")
    assert result.exact == Decimal(57) and len(result.members) == 1
    assert result.members[0].key.field == "restingHeartRate"
    assert garmin.method_version == "garmin/resting_bpm/raw_backup/1"
    assert garmin.day == DAY
    [sleep] = [
        cell for cell in book.cells if cell.provider == "GARMIN" and cell.metric == "sleep_seconds"
    ]
    sleep_decision = boundary.admission_for(book, sleep, "selected")
    assert len(sleep_decision.members) == 1
    assert {origin.table for origin in sleep_decision.members[0].origins} == {
        SleepSession.__tablename__,
        GarminRawRecord.__tablename__,
    }
    assert len(sleep_decision.witnesses) == 2
    assert sleep_decision.witnesses == today.selected["sleep_seconds"].evidence.ids


def _selected_budget_state(budget):
    return budget.inputs.copy(), budget.size, budget.member_rows()


async def check_selected_summary_refusal_boundary(sessions, monkeypatch, scenario):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import canonical_daily
    from app.services.readers import AdmissionBuilder, DailyInputBudget
    from support.daily_validity_google import discordant_rest

    await store(sessions, "steps", steps(count=13))
    await store(sessions, REST, discordant_rest("remote"))
    if scenario in {"physical", "physical-parent"}:
        await store(sessions, REST, *(summary(REST, letter, beatsPerMinute=59) for letter in "abc"))
    else:
        await store(sessions, REST, summary(REST, "aligned", beatsPerMinute=59))
    rows, capacity = 2, 16 * 1024**2
    if scenario.startswith("civil-byte"):
        rows = 3
        async with sessions() as session:
            capacity = sum(await _selected_summary_sizes(session)) - 1
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", rows)
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_BYTES", capacity)
    parent = DailyInputBudget(rows, capacity) if scenario.endswith("parent") else None
    builder = AdmissionBuilder()
    empty_book = builder.seal()
    async with sessions() as session:
        context = selected_build_context()
        if scenario != "physical":
            before = _selected_budget_state(parent) if parent else None
            with pytest.raises(canonical_daily.BudgetError, match="^input_budget_exceeded$"):
                await context.build(session, DAY, "UTC", budget=parent, builder=builder)
            assert builder.seal() == empty_book
            assert parent is None or _selected_budget_state(parent) == before
            return
        result = await context.build(session, DAY, "UTC", builder=builder)
    assert result.scope.skipped.count(("google.resting_bpm", "input_budget_exceeded")) == 1
    assert result.selected["resting_bpm"].missing_reason == "input_budget_exceeded"
    assert result.selected["steps"].value == 13 and result.selected["steps"].evidence.count == 1
    assert [row[3] for row in result.input_members] == [("google.steps",)]
    assert {group.metric for group in result.streams} == {"steps"}
    assert {key.metric for key in builder.seal().streams} == {"steps"}


class _SelectedSummaryCursor:
    def __init__(self, rows, observed, canonical):
        self.rows = rows
        self.observed = observed
        self.canonical = canonical

    def _record(self, row):
        if self.canonical:
            self.observed.deliveries.append(
                ("scientific", row.id, row.payload_hash, (row.summary_json,))
            )
        else:
            identifier, version = row[-8:-6]
            self.observed.deliveries.append(("display", identifier, version, tuple(row[1:-9])))

    async def __aiter__(self):
        if self.observed.prefetch:
            # This two-row fixture models a cursor that prefetched both masked rows.
            rows = await self.rows.all()
            for row in rows:
                self._record(row)
            for row in rows:
                yield row
            return
        async for row in self.rows:
            self._record(row)
            if len(self.observed.deliveries) == 2 and self.observed.interrupt is not None:
                raise self.observed.interrupt
            yield row

    async def close(self):
        await self.rows.close()
        self.observed.closed.append(self.canonical)


class _SelectedSummaryObservation:
    def __init__(self, monkeypatch, *, interrupt=None, prefetch=False):
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.services.interpretation import canonical_daily, google_summary_values

        self.deliveries, self.closed, self.parsed, self.scientific, self.display = (
            [],
            [],
            [],
            [],
            [],
        )
        self.interrupt = interrupt
        self.prefetch = prefetch
        stream = AsyncSession.stream
        scientific = canonical_daily._summary_observations
        display = google_summary_values.summary_value

        async def watch(session, statement, *args, **kwargs):
            rows = await stream(session, statement, *args, **kwargs)
            sql = str(statement)
            if "summary_days" in sql and ("summary_admission" in sql or "summary_json" in sql):
                return _SelectedSummaryCursor(rows, self, "summary_json" in sql)
            return rows

        def parser(function):
            def observe(body, **kwargs):
                result = function(body, **kwargs)
                self.parsed.append((body, result))
                return result

            return observe

        def observe_scientific(read, groups, raw, source, payload):
            self.scientific.append((raw.id, raw.payload_hash, source, payload))
            return scientific(read, groups, raw, source, payload)

        def observe_display(metric, payload, fields):
            self.display.append(payload)
            return display(metric, payload, fields)

        monkeypatch.setattr(AsyncSession, "stream", watch)
        for module in (canonical_daily, google_summary_values):
            monkeypatch.setattr(module, "exact_json_loads", parser(module.exact_json_loads))
        monkeypatch.setattr(canonical_daily, "_summary_observations", observe_scientific)
        monkeypatch.setattr(google_summary_values, "summary_value", observe_display)


async def _observed_selected_summary(session, context, patch, day, timezone, **kwargs):
    with patch.context() as observe:
        seen = _SelectedSummaryObservation(observe)
        built = await context.build(session, day, timezone, **kwargs)
    return built, seen


async def _seed_masked_summary(sessions, scenario):
    from app.models.health import RestingHeartRate
    from support.daily_validity_google import _raw, discordant_rest, supersede_rest

    if scenario == "fractional-day":
        record = summary(REST, "fractional", day=DAY, beatsPerMinute=61)
        payload = record["dailyRestingHeartRate"]
        payload["date"] = {"year": 2026, "month": 9, "day": PROBE}
        async with sessions.begin() as session:
            await retain(session, REST, record, "29.00000000000000000000000000001", T0, None)
        return
    record = discordant_rest("excluded")
    await store(sessions, REST, record)
    if scenario == "superseded":
        holder = summary(REST, "holder", DAY + timedelta(days=1), beatsPerMinute=62)
        await store(sessions, REST, holder)
    async with sessions.begin() as session:
        raw = await _raw(session, record)
        if scenario == "raw-quarantined":
            raw.is_quarantined = True
        elif scenario == "normalized-quarantined":
            result = await session.execute(
                update(RestingHeartRate)
                .where(RestingHeartRate.google_data_point_id == record["name"])
                .values(is_quarantined=True)
            )
            assert result.rowcount == 1
        elif scenario == "deleted":
            raw.source_deleted_at = T0 + timedelta(days=2)
        else:
            session.add(supersede_rest(raw, await _raw(session, holder)))


async def check_selected_summary_single_delivery(
    sessions, monkeypatch, scenario, timezone, prepared
):
    from app.core.records import RecordType
    from app.parsers.common import payload_for
    from app.services.dashboard_views import dashboard_daily, selected_build_context
    from app.services.interpretation import canonical_daily, google_daily_readers
    from app.services.interpretation.canonical_types import SelectedBuildRequest, bind_prepared_day
    from support.daily_validity_google import discordant_rest

    context = selected_build_context()
    day = DAY + timedelta(days=scenario == "charge-only")
    if scenario in {"mixed", "all-refused"}:
        await store(sessions, REST, summary(REST, "b", beatsPerMinute=59))
    if scenario in {"mixed", "charge-only"}:
        await store(sessions, REST, discordant_rest("a", value=0))
    if scenario == "missing-handoff":
        start_archive = dashboard_daily.DailyTrace.start_archive

        def without_capture(trace, name):
            archive = start_archive(trace, name)
            archive.summary_capture = None
            return archive

        monkeypatch.setattr(dashboard_daily.DailyTrace, "start_archive", without_capture)
        async with sessions() as session:
            with pytest.raises(canonical_daily.BudgetError, match="^inputs_changed_retry$"):
                await context.build(session, DAY, timezone)
        return
    if scenario not in {"mixed", "charge-only", "all-refused", "empty"}:
        await _seed_masked_summary(sessions, scenario)
    if scenario == "all-refused":
        for kind in canonical_daily.DAILY_FIELDS:
            if kind != REST:
                await store(sessions, kind, summary(kind, "refused"))
        monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", 0)
    monkeypatch.setattr(google_daily_readers, "_SUMMARY_BATCH", 1)
    async with sessions() as session:
        inputs = (await context.prepare(session, (day,), timezone))[day] if prepared else None
        request = SelectedBuildRequest(day, timezone, context.selection_key, prepared=inputs)
        with bind_prepared_day(session, request):
            built, seen = await _observed_selected_summary(
                session, context, monkeypatch, day, timezone
            )
    if scenario != "mixed":
        assert seen.parsed == seen.display == seen.scientific == []
        assert all(not any(value is not None for value in row[3]) for row in seen.deliveries)
        assert built.streams == []
        expected = int(scenario not in {"all-refused", "empty"})
        assert built.input_rows == len(seen.deliveries) == expected
        assert seen.closed == ([] if scenario == "all-refused" else [False])
        assert (
            "resting_bpm" in built.missing_metrics
            and "resting_bpm" in built.selected_missing_metrics
        )
        return
    assert len(seen.deliveries) == len(seen.parsed) == 2, [
        (arm, len(columns[0])) for arm, _, _, columns in seen.deliveries
    ]
    assert seen.closed == [False]
    assert len(seen.scientific) == len(seen.display) == 2
    assert [len(body) for body, _ in seen.parsed] == [202, 262]
    display_ids = [identifier for _, identifier, _, _ in seen.deliveries]
    assert [row[0] for row in seen.scientific] == display_ids[::-1]
    for (_, identifier, version, columns), (body, document), display in zip(
        seen.deliveries, seen.parsed, seen.display, strict=True
    ):
        assert columns[0] == body
        [(_, _, source, payload)] = [
            row for row in seen.scientific if row[:2] == (identifier, version)
        ]
        assert source is document["dataSource"]
        assert payload is display is payload_for(RecordType(REST), document)
    assert built.selected["resting_bpm"].value == built.streams[0].value == 59
    assert built.selected["resting_bpm"].rival_records == 0
    assert "resting_bpm" not in built.missing_metrics
    assert "resting_bpm" not in built.selected_missing_metrics


def _native_raw_size(session):
    from sqlalchemy import LargeBinary, func

    raw = RawHealthData
    identifier, body = cast(raw.id, Text), cast(raw.raw_json, Text)
    if database(session).raw_json_respells_numbers:
        return func.octet_length(identifier) + func.octet_length(body)
    return func.length(cast(identifier, LargeBinary)) + func.length(cast(body, LargeBinary))


async def _selected_summary_sizes(session):
    return (
        await session.scalars(select(_native_raw_size(session)).select_from(RawHealthData))
    ).all()


async def _selected_rest_version(sessions, record):
    raw = RawHealthData
    async with sessions() as session:
        row = (
            await session.execute(
                select(raw.id, raw.payload_hash, _native_raw_size(session)).where(
                    raw.google_data_point_id == record["name"]
                )
            )
        ).one()
        return row, 4 * database(session).raw_json_respells_numbers


async def check_selected_summary_correction_boundary(sessions, monkeypatch, when, change):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.records import RecordType
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import canonical_daily
    from app.services.readers import AdmissionBuilder, DailyInputBudget
    from support.daily_validity_google import _rest_replacement, discordant_rest

    initial = discordant_rest("a", hours=1)
    if change == "shrink":
        initial[RecordType(REST).json_key]["padding"] = "x"
    replacement = _rest_replacement(1, 16 * 1024**2 + 1 if change == "grow" else 0)
    if change == "disappear":
        replacement = discordant_rest("a", value=62, hours=72, day=DAY + timedelta(days=3))
    await store(sessions, REST, initial)
    (identifier, version, charge), offset = await _selected_rest_version(sessions, initial)
    assert charge == (311 if change == "shrink" else 295) + offset
    parent = DailyInputBudget(50_000, 16 * 1024**2)
    parent.add(RawHealthData.__tablename__, identifier, charge, scope="google.resting_bpm")
    prior = _selected_budget_state(parent)
    builder = AdmissionBuilder()
    old_book = builder.seal()
    committed = []
    context = selected_build_context()
    async with sessions() as reader:
        connection = await reader.connection()
        if offset:
            assert await reader.scalar(text("SHOW transaction_isolation")) == "read committed"

        reservations = []

        async def correct():
            assert reservations == [{(RawHealthData.__tablename__, identifier): charge}]
            if change == "unchanged":
                return
            from app.google_health.data_types import REGISTRY
            from app.services.archive.storage import store_records

            async with sessions.begin() as writer:
                other = await writer.connection()
                assert (await connection.get_raw_connection()).driver_connection is not (
                    await other.get_raw_connection()
                ).driver_connection
                await store_records(writer, REGISTRY[REST], [replacement])
            (written_id, new_hash, new_size), _ = await _selected_rest_version(
                sessions, replacement
            )
            assert written_id == identifier and new_hash != version
            committed.append((new_hash, new_size))

        with monkeypatch.context() as patch:
            stream, groups = AsyncSession.stream, canonical_daily._daily_groups
            preflight = canonical_daily._preflight_google

            async def observe_reservation(session, request, budget, **kwargs):
                await preflight(session, request, budget, **kwargs)
                reservations.append(budget.inputs.copy())

            patch.setattr(canonical_daily, "_preflight_google", observe_reservation)

            async def before_statement(session, statement, *args, **kwargs):
                if "summary_admission" in str(statement):
                    await correct()
                return await stream(session, statement, *args, **kwargs)

            async def after_collection(*args, **kwargs):
                assert seen.closed == [False] and len(seen.parsed) == 1
                await correct()
                return await groups(*args, **kwargs)

            if when == "before":
                patch.setattr(AsyncSession, "stream", before_statement)
            else:
                patch.setattr(canonical_daily, "_daily_groups", after_collection)
            seen = _SelectedSummaryObservation(patch)
            if when == "before" and change in {"grow", "shrink", "disappear"}:
                reason = (
                    "inputs_changed_retry" if change == "disappear" else "input_budget_exceeded"
                )
                with pytest.raises(canonical_daily.BudgetError, match=f"^{reason}$"):
                    await context.build(reader, DAY, "UTC", budget=parent, builder=builder)
                assert seen.parsed == seen.scientific == seen.display == []
                assert len(seen.deliveries) == int(change != "disappear")
                assert all(all(value is None for value in row[3]) for row in seen.deliveries)
                assert seen.closed == [False] and builder.seal() == old_book
            else:
                built = await context.build(reader, DAY, "UTC", budget=parent, builder=builder)
                expected = 62 if when == "before" and change == "equal" else 61
                digest = committed[0][0] if expected == 62 else version
                _assert_selected_rest_version(built, expected, identifier, digest, charge)
                assert len(seen.parsed) == len(seen.deliveries) == 1
                assert seen.closed == [False]
        assert reader.in_transaction()
    assert len(committed) == int(change != "unchanged")
    assert _selected_budget_state(parent) == prior
    if committed:
        await _check_fresh_selected_version(
            sessions, context, change, (identifier, *committed[0], charge), parent, offset
        )


async def _check_fresh_selected_version(sessions, context, change, costs, parent, offset):
    from app.services.interpretation.canonical_daily import BudgetError

    identifier, new_hash, new_size, charge = costs
    async with sessions() as session:
        if change == "disappear":
            gone = await context.build(session, DAY, "UTC", budget=parent)
            assert gone.input_rows == 0 and gone.streams == []
            returned = await context.build(session, DAY + timedelta(days=3), "UTC")
            _assert_selected_rest_version(returned, 62, identifier, new_hash, new_size)
        elif change == "grow":
            assert new_size == 16_777_527 + offset
            cold = await context.build(session, DAY, "UTC")
            assert cold.selected["resting_bpm"].missing_reason == "input_budget_exceeded"
            assert cold.input_rows == 0 and cold.streams == []
            with pytest.raises(BudgetError, match="^input_budget_exceeded$"):
                await context.build(session, DAY, "UTC", budget=parent)
        else:
            latest = await context.build(session, DAY, "UTC")
            _assert_selected_rest_version(latest, 62, identifier, new_hash, new_size)
            if new_size != charge:
                with pytest.raises(BudgetError, match="^input_budget_exceeded$"):
                    await context.build(session, DAY, "UTC", budget=parent)


def _assert_selected_rest_version(built, value, identifier, version, charge):
    cell = built.selected["resting_bpm"]
    [group] = built.streams
    [observation] = group.observations
    witness = raw_reference("google", identifier, version)
    assert cell.value == group.value == observation.value == value
    assert cell.evidence.ids == (witness,) and observation.evidence_id == witness
    assert built.input_rows == 1 and built.input_bytes == charge


async def check_selected_summary_atomic_credit(sessions, monkeypatch, scenario):
    from asyncio import CancelledError

    from sqlalchemy import event

    from app.services.dashboard_views import dashboard_daily, selected_build_context
    from app.services.interpretation import (
        canonical_daily,
        google_daily_readers,
        google_summary_values,
    )
    from app.services.readers import AdmissionBuilder, DailyInputBudget
    from support.daily_validity_google import discordant_rest

    aligned, remote = discordant_rest("a", hours=1), discordant_rest("remote", value=59)
    if scenario == "conflict":
        remote = discordant_rest("a", hours=24)
    await store(sessions, REST, aligned, remote)
    (identifier, _, size), offset = await _selected_rest_version(sessions, aligned)
    raw = RawHealthData.__tablename__
    grandparent = DailyInputBudget(8, 4096)
    parent = DailyInputBudget(8, 4096, grandparent)
    if scenario == "conflict":
        # Set up sizes independently, then attach the already conflicting ancestor.
        parent.previous = None
        parent.add(raw, identifier, size, scope="current")
        grandparent.add(raw, identifier, size + 1, scope="ancestor")
        parent.previous = grandparent
    else:
        grandparent.add(raw, identifier, size, scope="ancestor")
        parent.add(raw, identifier, size, scope="parent")
        await store(sessions, "steps", steps(count=13))
        (_, _, remote_size), _ = await _selected_rest_version(sessions, remote)
        async with sessions() as session:
            step_size = await session.scalar(
                select(_native_raw_size(session)).where(RawHealthData.data_type == "steps")
            )
        parent.max_bytes = size + remote_size + step_size - (scenario == "short")
        assert size == 295 + offset
    before = tuple(map(_selected_budget_state, (parent, grandparent)))
    builder = AdmissionBuilder()
    empty_book = builder.seal()
    engine = sessions.kw["bind"].sync_engine
    sql = []

    def statement(*args):
        sql.append(args[2])

    with monkeypatch.context() as patch:
        failure = {"fetch": RuntimeError("interrupted fetch"), "cancel": CancelledError()}.get(
            scenario
        )
        seen = _SelectedSummaryObservation(patch, interrupt=failure, prefetch=scenario == "short")
        begin_trace = dashboard_daily.DailyTrace.start_archive
        traces = []

        def observe_trace(daily, name):
            trace = begin_trace(daily, name)
            if name == "google":
                traces.append((trace, trace.builder.seal(), trace.budget.member_rows()))
            return trace

        patch.setattr(dashboard_daily.DailyTrace, "start_archive", observe_trace)
        if scenario == "parse":
            failure = ValueError("synthetic decoder error")
            decode = google_summary_values.exact_json_loads

            def reject(*args, **kwargs):
                if seen.parsed:
                    raise failure
                return decode(*args, **kwargs)

            patch.setattr(google_summary_values, "exact_json_loads", reject)
        if scenario == "later-archive-read":
            failure = CancelledError()

            async def cancel_steps(*args, trace, **kwargs):
                assert len(trace.summary_capture.rows) == 2 and trace.scalars
                raise failure

            patch.setattr(google_daily_readers, "read_steps", cancel_steps)
        event.listen(engine, "before_cursor_execute", statement)
        try:
            async with sessions() as session:
                context = selected_build_context()
                if failure is not None:
                    with pytest.raises(type(failure)) as caught:
                        await context.build(session, DAY, "UTC", budget=parent, builder=builder)
                    assert caught.value is failure
                elif scenario in {"conflict", "short"}:
                    with pytest.raises(
                        canonical_daily.BudgetError, match="^input_budget_exceeded$"
                    ):
                        await context.build(session, DAY, "UTC", budget=parent, builder=builder)
                else:
                    built = await context.build(session, DAY, "UTC", budget=parent, builder=builder)
                    assert built.selected["steps"].value == 13
                    assert built.input_rows == len(parent.inputs) == 3
                    assert built.input_bytes == parent.size == parent.max_bytes
                    assert builder.seal().winners
                    return
                if scenario != "conflict":
                    assert session.in_transaction()
        finally:
            event.remove(engine, "before_cursor_execute", statement)
    assert tuple(map(_selected_budget_state, (parent, grandparent))) == before
    assert builder.seal() == empty_book
    if scenario == "conflict":
        assert sql == []
    else:
        assert seen.closed == [False]
        assert seen.scientific == []
        [(trace, prior_book, prior_members)] = traces
        assert trace.scalars == trace.decoded_summaries == {}
        assert trace.builder.seal() == prior_book
        assert trace.budget.member_rows() == prior_members
        assert trace.summary_capture.rows == [] and not trace.summary_capture.complete
        assert len(trace.summary_capture.pending) == 1
        if scenario == "short":
            assert len(seen.deliveries) == 2
            assert all(all(value is None for value in row[3]) for row in seen.deliveries)


async def check_selected_remote_zero_is_diagnostic_only(sessions):
    from app.core.plugin_evidence_codec import encode_json
    from app.services.dashboard_views import selected_build_context
    from app.services.identities import Policy
    from support.daily_validity_google import discordant_rest

    b, a = summary(REST, "b", beatsPerMinute=59), discordant_rest("a", value=0)
    await store(sessions, REST, b)
    (b_id, b_version, _), _ = await _selected_rest_version(sessions, b)
    b_witness = raw_reference("google", b_id, b_version)
    contexts = (
        selected_build_context(policy=Policy()),
        selected_build_context(policy=Policy(activity=("FITBIT", "GARMIN", "HEALTH_KIT"))),
    )
    assert contexts[0].selection_key != contexts[1].selection_key
    async with sessions() as session:
        warm = [await context.build(session, DAY, "UTC") for context in contexts]
    await store(sessions, REST, a)
    (identifier, version, charge), offset = await _selected_rest_version(sessions, a)
    witness = raw_reference("google", identifier, version)
    async with sessions() as session:
        from app.core.timeutil import as_utc

        stored_end = await session.scalar(
            select(RawHealthData.source_end_time).where(RawHealthData.id == identifier)
        )
        for before, context in zip(warm, contexts, strict=True):
            fresh = await context.build(session, DAY, "UTC")
            assert fresh.selected == before.selected
            [previous] = before.streams
            [current] = fresh.streams
            assert current.value == previous.value == 59 and current.definition == "daily_resting"
            expected = previous.model_dump(exclude_unset=True)
            expected["observations"].append(
                {
                    "record": a["name"],
                    "value": None,
                    "source_day": str(DAY),
                    "source_start": "2026-09-30T00:00:00+00:00",
                    "source_end": as_utc(stored_end).isoformat() if stored_end else None,
                    "source_timezone": None,
                    "field": "beatsPerMinute",
                    "assumptions": ["zero_measurement:beatsPerMinute"],
                    "evidence_id": witness,
                }
            )
            expected["uncertainties"] = ["missing_observations", "zero_measurement:beatsPerMinute"]
            assert current.model_dump(exclude_unset=True) == expected
            assert (before.input_rows, before.input_bytes) == (1, 234 + offset)
            assert (fresh.input_rows, fresh.input_bytes) == (2, 528 + 2 * offset)
            assert (
                RawHealthData.__tablename__,
                str(identifier),
                charge,
                ("google.resting_bpm",),
            ) in fresh.input_members
            cell = fresh.selected["resting_bpm"]
            assert cell.alternatives == () and cell.evidence.count == 1 and cell.rival_records == 0
            assert cell.evidence.ids == (b_witness,)
            assert cell.evidence.digest == sha256(encode_json(["set", 1, [b_witness]])).hexdigest()


def assert_umay_civil_replies(replies, requests, days, refused_days, identifier, diagnostics):
    from app.services.umay.codex_health import EVIDENCE_FORM_TEXT

    expected_paths = {
        "daily": "derived.days[].result.streams[].observations[].record",
        "baseline": "summaries[].evidence[].record",
    }
    expected_warnings = []
    cases = [(request["action"], day) for request in requests for day in days]
    assert len(replies) == len(cases)
    for (action, day), reply in zip(cases, replies, strict=True):
        assert identifier not in str(reply) and identifier[:8] not in str(reply)
        if day in refused_days:
            assert reply == {
                "schema_version": "2",
                "code": "evidence_form_unsupported",
                "reason_codes": ["evidence_form_unsupported"],
                "form_category": "bare_digest",
                "error": EVIDENCE_FORM_TEXT,
            }, (action, day)
            expected_warnings.append(
                "Umay selection evidence refused: "
                f"field {expected_paths[action]}, form bare digest, action {action}"
            )
        else:
            assert "code" not in reply and "error" not in reply, (action, day, reply.get("code"))
    actual_warnings = [
        row.getMessage() for row in diagnostics if row.name == "app.services.umay.codex_health"
    ]
    assert actual_warnings == expected_warnings
    assert all(identifier[:8] not in row.getMessage() for row in diagnostics)


async def check_umay_civil_record_delivery(sessions, case, identifier, caplog):
    from derived_records import point

    from app.services.umay.codex_health import read_health
    from app.services.umay.selection_readiness import selection_form_counts
    from support.selection_recipient import keyed_settings

    kind, payload, requests, days = case
    await store(sessions, kind, point(kind, "civil", payload) | {"name": identifier})
    counts = await selection_form_counts(sessions)
    assert counts.checked == 1 and counts.unsendable == {(kind, "bare_digest"): 1}
    replies = [
        await read_health(
            sessions,
            {**request, "start_date": str(day), "end_date": str(day), "timezone": "UTC"},
            settings=keyed_settings(healthos_sources="google"),
        )
        for request in requests
        for day in days
    ]
    assert_umay_civil_replies(replies, requests, days, {DAY}, identifier, caplog.records)


# Run 4b · paid replay through a sealed window


def native_books(context, dates, timezone):
    """The independent producer control: one native selected build per day."""

    async def build(session):
        books = {}
        for day in dates:
            builder = daily_admission.AdmissionBuilder()
            await context.build(session, day, timezone, builder=builder)
            books[day] = builder.seal()
        return books

    return build


def assert_same_books(native, replayed):
    """Sealed keys, terms, operands, spans, origins, order, links, winners and reductions."""
    assert native.keys() == replayed.keys()
    for day, expected in native.items():
        found = replayed[day]
        for name in ("streams", "cells", "winners", "reductions"):
            assert list(getattr(found, name).items()) == list(getattr(expected, name).items()), (
                day,
                name,
            )


class _BodyDecodes:
    """Count every raw body decode through each module's bound parser entry point."""

    def __init__(self, monkeypatch, marker):
        import sys

        from app.core import daily_operands

        self.calls = []
        original = daily_operands.exact_json_loads

        def counted(text, **kwargs):
            if isinstance(text, str) and marker in text:
                self.calls.append(kwargs)
            return original(text, **kwargs)

        for module in list(sys.modules.values()):
            if (getattr(module, "__name__", "") or "").startswith("app.") and (
                getattr(module, "exact_json_loads", None) is original
            ):
                monkeypatch.setattr(module, "exact_json_loads", counted)


_NOT_A_BODY = re.compile(
    r"(octet_length\(CAST\([\w.]*raw_json AS TEXT\)\)"
    r"|length\(CAST\(CAST\([\w.]*raw_json AS TEXT\) AS BLOB\)\)"
    r"|[\w.]*raw_json ->>? )"
)


def body_statements(statements):
    """Statements that can return retained raw text: raw_json anywhere except a byte
    count or a JSON path extraction (the civil key)."""
    return [statement for statement in statements if "raw_json" in _NOT_A_BODY.sub("", statement)]


async def _measured_replay(sessions, context, dates, statements):
    from app.services.interpretation.daily_replay import load_paid, plan_window, replay_window

    async with sessions() as session:
        plan = await plan_window(session, dates, "UTC", context=context)
        planned = len(statements)
        await load_paid(session, plan)
        loaded = len(statements)
        window = await replay_window(session, plan, context=context)
    return plan, window, statements[planned:loaded], statements[loaded:]


async def check_fourteen_day_replay_decodes_once(sessions, monkeypatch):
    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import build_range

    replay = getattr(interpretation, "daily_replay", None)
    assert replay is not None and callable(getattr(replay, "replay_window", None)), (
        "a warm window must be replayable from its paid inputs without per-day reads"
    )
    context = selected_build_context()
    dates = tuple(DAY + timedelta(days=offset) for offset in range(14))
    record = steps("fourteen", 20160, T0, T0 + timedelta(days=14))
    await store(sessions, "steps", record)
    await build_range(sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True)
    async with sessions() as session:
        [identifier] = (
            await session.scalars(
                select(RawHealthData.id).where(RawHealthData.data_type == "steps")
            )
        ).all()
        native = await native_books(context, dates, "UTC")(session)
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    decodes = _BodyDecodes(monkeypatch, record["name"])
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        runs = []
        for window_dates in (dates, dates, dates[:1]):
            statements.clear()
            decodes.calls.clear()
            plan, window, load, replayed = await _measured_replay(
                sessions, context, window_dates, statements
            )
            runs.append((plan, window, list(load), list(replayed), list(decodes.calls)))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    for plan, window, load, replayed, calls in runs[:2]:
        assert plan.raw_ids("google.steps") == (identifier,)
        assert plan.occurrences("google.steps", identifier) == dates
        # One returned retained body, decoded once, and no other body statement.
        assert len(load) == 2 and body_statements(load) == load[1:]
        assert not body_statements(replayed)
        assert calls == [{"retain_wire_types": True}]
        for day in dates:
            book = window.books[day]
            [key] = list(book.streams)
            assert daily_admission.admission_for(book, key, "scientific").exact == 1440
            winner = book.winners[day, "steps"]
            assert daily_admission.admission_for(book, winner, "selected").value == 1440
        assert_same_books(native, window.books)
    # Metadata is batched over the window: one day and fourteen days read alike.
    assert len(runs[2][3]) == len(runs[0][3]) == len(runs[1][3])


async def _replay_google_scenario(sessions):
    hrv, oxygen = "daily-heart-rate-variability", "daily-oxygen-saturation"
    following = DAY + timedelta(days=1)
    hour, minute = timedelta(hours=1), timedelta(minutes=1)
    await store(
        sessions,
        REST,
        summary(REST, "a", DAY, beatsPerMinute=59),
        summary(REST, "β", DAY, beatsPerMinute=61),
        summary(REST, "zero", DAY, beatsPerMinute=0),
        summary(REST, "negative", following, beatsPerMinute=-1),
        summary(REST, "phone", following, PHONE, beatsPerMinute=62),
    )
    await store(
        sessions,
        hrv,
        summary(hrv, "long-zero", DAY, averageHeartRateVariabilityMilliseconds=0),
        summary(hrv, "short", DAY, rmssd=31),
    )
    await store(
        sessions,
        oxygen,
        summary(oxygen, "minus", following, averagePercentage=-1),
        summary(oxygen, "ok", following, averagePercentage=97),
    )
    await store(
        sessions,
        "steps",
        steps("long", 4320, T0 - 12 * hour, T0 + 60 * hour),
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(3)),
        steps("negative", -1, T0 + 5 * hour, T0 + 6 * hour),
        steps("phone", 30, T0 + 7 * hour, T0 + 8 * hour, source=PHONE),
    )
    await store(
        sessions,
        "sleep",
        sleep("night", T0 - 2 * hour, T0 + 6 * hour, summary={"minutesAsleep": 420}),
        sleep("nap", T0 + 13 * hour, T0 + 14 * hour, summary={"minutesAsleep": 50}),
        sleep("bad", T0 + 25 * hour, T0 + 27 * hour, summary={"minutesAsleep": -1}),
    )
    raw_only = steps("raw-only", 10**100, T0 + 5 * hour, T0 + 6 * hour)
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id == summary(REST, "zero")["name"])
            .values(is_quarantined=True)
        )
        # A raw-only interval: scientific evidence without a normalized projection.
        await session.execute(
            insert(RawHealthData).values(
                data_type="steps",
                google_data_point_id=raw_only["name"],
                raw_json=raw_only,
                payload_hash=payload_hash(raw_only),
                source_start_time=T0 + 5 * hour,
                source_end_time=T0 + 6 * hour,
                first_seen_at=T0,
                last_seen_at=T0,
            )
        )
        # A later sighting of "a" reverses the equal-sighting order of the two rivals.
        identifier = await session.scalar(
            select(RawHealthData.id).where(
                RawHealthData.google_data_point_id == summary(REST, "a")["name"]
            )
        )
        await session.execute(
            insert(RawHealthDataSeen).values(raw_id=identifier, last_seen_at=T0 + hour)
        )
    return None, (DAY - timedelta(days=1), DAY, following, following + timedelta(days=1))


async def _replay_five_day_scenario(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest
    from test_daily_validity_consumers import add_garmin_rest

    from support.daily_validity_sleep import apple_settings

    dates = tuple(DAY + timedelta(days=offset) for offset in range(-1, 4))
    await store(
        sessions,
        REST,
        *(
            summary(REST, day.isoformat(), day=day, beatsPerMinute=61 if day == DAY else 0)
            for day in dates
        ),
    )
    await add_garmin_rest(sessions, dates[1], 56, primary=True)
    await add_garmin_rest(sessions, dates[2], 57)
    await ingest(
        sessions,
        *(
            quantity("RestingHeartRate", 58, "count/min", T0 + (day - DAY) + timedelta(hours=8))
            for day in dates[1:4]
        ),
    )
    return apple_settings(), dates


async def _replay_refused_scenario(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest

    settings, dates = await _replay_five_day_scenario(sessions)
    hour = timedelta(hours=1)
    # Four Google step inputs on D refuse that scope only; the first also crosses into
    # D-1, where it stays paid. A second Apple sample on D+1 refuses Apple's rest there,
    # while its D and D+2 scopes stay paid. Garmin's rest exceeds three rows on its dates.
    await store(
        sessions,
        "steps",
        steps("refused-0", 30, T0 - 2 * hour, T0 + hour),
        *(steps(f"refused-{i}", 10, T0 + i * hour, T0 + (i + 1) * hour) for i in range(1, 4)),
    )
    await ingest(sessions, quantity("RestingHeartRate", 60, "count/min", T0 + timedelta(hours=33)))
    return settings, dates


async def _replay_apple_scenario(sessions):
    from apple_norm_records import quantity
    from apple_norm_records import sleep as apple_sleep
    from test_apple_readers import ingest

    from support.daily_validity_sleep import apple_settings

    hour, minute = timedelta(hours=1), timedelta(minutes=1)
    following = DAY + timedelta(days=1)
    await ingest(
        sessions,
        # Steps across midnight, a rejected negative neighbour and a second day.
        quantity("StepCount", 120, "count", T0 - 30 * minute, T0 + 30 * minute),
        quantity("StepCount", 300, "count", T0 + 9 * hour, T0 + 10 * hour),
        quantity("StepCount", -5, "count", T0 + 10 * hour, T0 + 11 * hour),
        quantity("StepCount", 80, "count", T0 + 33 * hour, T0 + 34 * hour),
        # Two nights, the second split in fragments.
        apple_sleep("AsleepCore", T0 - 2 * hour, T0 + 2 * hour),
        apple_sleep("AsleepDeep", T0 + 22 * hour, T0 + 23 * hour),
        apple_sleep("AsleepREM", T0 + 23 * hour, T0 + 25 * hour),
        apple_sleep("Awake", T0 + 25 * hour, T0 + 25 * hour + 10 * minute),
        quantity("HeartRateVariabilitySDNN", 41, "ms", T0 + 3 * hour),
        quantity("HeartRateVariabilitySDNN", 43, "ms", T0 + 4 * hour),
        quantity("OxygenSaturation", 0.97, "%", T0 + 5 * hour),
        quantity("OxygenSaturation", 0.95, "%", T0 + 29 * hour),
        quantity("RestingHeartRate", 58, "count/min", T0 + 8 * hour),
        quantity("RestingHeartRate", 57, "count/min", T0 + 9 * hour),
    )
    return apple_settings(), (DAY - timedelta(days=1), DAY, following)


async def _replay_garmin_scenario(sessions):
    from test_daily_validity_consumers import add_garmin_rest

    from app.models.health import RestingHeartRate
    from support.daily_validity_sleep import add_projections, projection

    hour = timedelta(hours=1)
    following = DAY + timedelta(days=1)
    await add_garmin_rest(sessions, DAY, 56, primary=True)
    await add_garmin_rest(sessions, following, 57)
    # The backup binding is lost on the first date: its value cannot publish there.
    await add_garmin_rest(sessions, DAY - timedelta(days=1), 54, bind_backup=False)
    await add_projections(
        sessions,
        [
            projection(
                "garmin-night",
                T0 - 3 * hour,
                T0 + 5 * hour,
                provider="GARMIN",
                duration_seconds=28800,
                awake_seconds=1800,
                source_record_id="sleep:garmin-night",
            ),
            projection(
                "demo-night",
                T0 + 20 * hour,
                T0 + 27 * hour,
                provider="DEMO",
                duration_seconds=25200,
                awake_seconds=600,
                source_record_id="sleep:demo-night",
            ),
        ],
        False,
    )
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="DEMO",
                google_data_point_id="demo-rest",
                source_record_id=f"resting-heart-rate:{following}",
                timestamp=T0 + timedelta(days=1),
                bpm=55,
            )
        )
    return None, (DAY - timedelta(days=1), DAY, following)


REPLAY_SCENARIOS = {
    "google": _replay_google_scenario,
    "five-day": _replay_five_day_scenario,
    "refused": _replay_refused_scenario,
    "apple": _replay_apple_scenario,
    "apple-refused-2": _replay_apple_scenario,
    "apple-refused-6": _replay_apple_scenario,
    "garmin-demo": _replay_garmin_scenario,
    "garmin-demo-refused-3": _replay_garmin_scenario,
    "garmin-demo-refused-4": _replay_garmin_scenario,
}
REPLAY_ROW_LIMITS = {
    "refused": 3,
    "apple-refused-2": 2,
    "apple-refused-6": 6,
    "garmin-demo-refused-3": 3,
    "garmin-demo-refused-4": 4,
}
REPLAY_PROVIDERS = {
    "google": {"GOOGLE"},
    "five-day": {"GOOGLE", "APPLE", "GARMIN"},
    "refused": {"GOOGLE", "APPLE"},
    "apple": {"APPLE"},
    "apple-refused-2": {"APPLE"},
    "apple-refused-6": {"APPLE"},
    "garmin-demo": {"GARMIN", "DEMO"},
    "garmin-demo-refused-3": {"GARMIN"},
    # The sample data's paid night is sealed like every direct aggregate (closing round).
    "garmin-demo-refused-4": {"GARMIN", "DEMO"},
}
_D0, _D1, _D2 = DAY - timedelta(days=1), DAY, DAY + timedelta(days=1)
REPLAY_REFUSALS = {
    "refused": {
        (_D1, "google.steps"),
        (_D2, "apple.resting_bpm"),
        (_D1, "garmin.resting_bpm"),
        (_D2, "garmin.resting_bpm"),
    },
    "apple-refused-2": {
        (_D0, "apple.sleep_seconds"),
        (_D1, "apple.hrv_ms"),
        (_D1, "apple.resting_bpm"),
        (_D1, "apple.sleep_seconds"),
        (_D1, "apple.steps"),
        (_D2, "apple.sleep_seconds"),
        (_D2, "apple.spo2"),
    },
    "apple-refused-6": {
        (_D1, "apple.hrv_ms"),
        (_D1, "apple.resting_bpm"),
        (_D1, "apple.sleep_seconds"),
        (_D1, "apple.spo2"),
        (_D2, "apple.sleep_seconds"),
    },
    "garmin-demo-refused-3": {
        (_D1, "garmin.resting_bpm"),
        (_D2, "demo.resting_bpm"),
        (_D2, "demo.sleep_seconds"),
    },
    "garmin-demo-refused-4": {(_D2, "demo.resting_bpm")},
}


REPLAY_SCANS = ("forward", "reversed")


async def _set_scan(session, scan):
    """Opposing scan plans for the control and the replay.

    SQLite returns every unordered scan in reverse; PostgreSQL forces heap (sequential)
    scans on the control and index scans on the replay, so any order the producers take
    from a scan instead of their own ORDER BY differs between the two."""
    if session.get_bind().dialect.name == "postgresql":
        if scan == "forward":
            for name in ("indexscan", "indexonlyscan", "bitmapscan"):
                await session.execute(text(f"SET LOCAL enable_{name} = off"))
        else:
            for name in ("seqscan", "bitmapscan"):
                await session.execute(text(f"SET LOCAL enable_{name} = off"))
    else:
        flag = "ON" if scan == "reversed" else "OFF"
        await session.execute(text(f"PRAGMA reverse_unordered_selects = {flag}"))


async def _reset_scan(session):
    if session.get_bind().dialect.name != "postgresql":
        await session.execute(text("PRAGMA reverse_unordered_selects = OFF"))


async def check_paid_replay_matches_native_build(sessions, scenario, scan="forward"):
    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import build_range

    replay = getattr(interpretation, "daily_replay", None)
    assert replay is not None and getattr(selected_build_context(), "replay", None), (
        "the native adapter decisions must be replayable from the paid inputs"
    )
    load_paid, plan_window, replay_window = (
        replay.load_paid,
        replay.plan_window,
        replay.replay_window,
    )

    from app.services.interpretation import canonical_daily

    settings, dates = await REPLAY_SCENARIOS[scenario](sessions)
    context = selected_build_context(settings)
    with pytest.MonkeyPatch.context() as patch:
        if scenario in REPLAY_ROW_LIMITS:
            patch.setattr(canonical_daily, "MAX_INPUT_RECORDS", REPLAY_ROW_LIMITS[scenario])
        await build_range(
            sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True
        )
        async with sessions() as session:
            await _set_scan(session, "forward")
            native = await native_books(context, dates, "UTC")(session)
    async with sessions() as session:
        await _set_scan(session, scan)
        try:
            plan = await plan_window(session, dates, "UTC", context=context)
            await load_paid(session, plan)
            window = await replay_window(session, plan, context=context)
        finally:
            await _reset_scan(session)
    providers = {cell.provider for book in native.values() for cell in book.cells}
    assert providers == REPLAY_PROVIDERS[scenario]
    refused = {key for key, reason in plan.skipped.items() if reason == "input_budget_exceeded"}
    assert refused == REPLAY_REFUSALS.get(scenario, set())
    if scenario == "refused":
        # One input paid on D-1 and refused on D authorizes only D-1.
        [crossing] = plan.raw_ids("google.steps")
        assert plan.occurrences("google.steps", crossing) == (_D0,)
    assert_same_books(native, window.books)


async def check_default_reads_scopes_before_payload(sessions):
    from dataclasses import replace

    from app.models.derived import DerivedDay
    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import BUILD_FAILED, build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    replay = interpretation.daily_replay
    assert callable(getattr(replay, "prepare_window", None)), (
        "missing scoped accounting must be prepared before the read snapshot"
    )
    context = selected_build_context()
    dates = (DAY - timedelta(days=1), DAY)
    await store(sessions, "steps", steps("kept", 20, T0, T0 + timedelta(hours=1)))
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    async def refusal(**kwargs):
        statements.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            async with sessions() as session:
                with pytest.raises(BudgetError) as refused:
                    await replay.plan_window(session, dates, "UTC", context=context, **kwargs)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        # Refused before any input statement: no body, no descriptor.
        assert not [s for s in statements if "raw_health_data" in s], statements
        return str(refused.value)

    # Unbuilt days and days without scoped accounting refuse; preparation fixes both once.
    assert await refusal() == "inputs_changed_retry"
    await build_range(sessions, dates[0], dates[-1], "UTC", context=context)
    async with sessions.begin() as session:
        # An older cache shape: the day without its private scoped accounting.
        for row in (await session.execute(select(DerivedDay))).scalars():
            row.result = {k: v for k, v in row.result.items() if k != "_scoped_input_members"}
    assert await refusal() == "inputs_changed_retry"
    assert await replay.prepare_window(sessions, dates, "UTC", context=context) == 2
    assert await replay.prepare_window(sessions, dates, "UTC", context=context) == 0
    async with sessions() as session:
        plan = await replay.plan_window(session, dates, "UTC", context=context)
        assert [day for day, scope in plan.paid if scope == "google.steps"] == list(dates)
        # An empty metric selection pays nothing and reads nothing.
        empty = await replay.plan_window(session, dates, "UTC", context=context, metrics=())
        assert not empty.paid and not empty.ledger.inputs
    # A dirty revision refuses before payload, and is not rebuilt by the read.
    await store(sessions, "steps", steps("late", 5, T0 + timedelta(hours=3)))
    assert await refusal() == "inputs_changed_retry"
    # A failed revision keeps the existing failure; preparation does not retry it.

    async def broken(*args, **kwargs):
        raise ValueError("synthetic-private-value 998877")

    await build_range(
        sessions,
        dates[0],
        dates[-1],
        "UTC",
        context=replace(context, build=broken),
        account_inputs=True,
    )
    assert await refusal() == BUILD_FAILED
    assert await replay.prepare_window(sessions, dates, "UTC", context=context) == 0
    assert await refusal() == BUILD_FAILED


class _NamedDecodes:
    """The step record names of every raw body decoded through any parser entry point."""

    def __init__(self, monkeypatch):
        import sys

        from app.core import daily_operands

        self.names: list[str] = []
        original = daily_operands.exact_json_loads

        def counted(text, **kwargs):
            if isinstance(text, str) and (found := re.search(r"synthetic/steps/([\w-]+)", text)):
                self.names.append(found.group(1))
            return original(text, **kwargs)

        for module in list(sys.modules.values()):
            if (getattr(module, "__name__", "") or "").startswith("app.") and (
                getattr(module, "exact_json_loads", None) is original
            ):
                monkeypatch.setattr(module, "exact_json_loads", counted)


class _PublicRead:
    """The public interpretation read with its preparation observed: each
    ``build_range`` count (the only builds, before the snapshot), every statement after
    preparation and the retained bodies the read returned. ``after_prepare`` runs
    between preparation and the read snapshot (a commit there must invalidate the old
    read)."""

    def __init__(self, sessions, monkeypatch):
        from app.services.umay import codex_health

        self.sessions = sessions
        self.builds: list[int] = []
        self.statements: list[str] = []
        self.after_prepare = None
        original = codex_health.build_range

        engine = sessions.kw["bind"]

        def observe(_conn, _cursor, statement, _params, _context, _many):
            self.statements.append(statement)

        async def prepared(*args, **kwargs):
            built = await original(*args, **kwargs)
            self.builds.append(built)
            if self.after_prepare is not None:
                await self.after_prepare()
            # Observed from the end of preparation: the read itself.
            event.listen(engine.sync_engine, "before_cursor_execute", observe)
            return built

        self._stop = lambda: (
            event.contains(engine.sync_engine, "before_cursor_execute", observe)
            and event.remove(engine.sync_engine, "before_cursor_execute", observe)
        )
        monkeypatch.setattr(codex_health, "build_range", prepared)

    async def __call__(self, action="baseline", **query):
        self.builds.clear()
        self.statements.clear()
        try:
            return await call(self.sessions, action, **query)
        finally:
            self._stop()

    @property
    def bodies(self):
        return _returned_bodies(self.statements)


async def check_default_reads_scopes_before_payload_public(sessions, monkeypatch):
    """S2.01 through the public default read. Preparation runs once before the snapshot
    (a missing day or missing scoped accounting is built there, exactly once); a revision
    dirtied after preparation, a failed revision or a drifted continuation refuses before
    any retained body is returned (``inputs_changed_retry``, ``stale_cursor``,
    ``derived_build_failed``), and the failed revision is not rebuilt by the read. An
    explicit basis without selected context is refused before any statement."""
    from dataclasses import replace

    from app.models.derived import DerivedDay
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.archive_query import ArchiveQuery
    from app.services.interpretation.derived import BUILD_FAILED, build_range
    from app.services.interpretation.health_interpretation import derived_window, interpret

    context = selected_build_context()
    earlier = DAY - timedelta(days=1)
    await store(
        sessions,
        "steps",
        steps("before", 30, T0 - timedelta(hours=20), T0 - timedelta(hours=19)),
        steps("kept", 20, T0, T0 + timedelta(hours=1)),
    )
    read = _PublicRead(sessions, monkeypatch)
    query = {"start_date": str(earlier), "end_date": str(DAY), "metric": "steps"}

    async def values(expected_builds):
        answer = await read(**query)
        assert read.builds == [expected_builds], read.builds
        assert len(read.bodies) == 1, read.bodies
        return [row["value"] for row in answer["summaries"]]

    async def refused(code, **extra):
        answer = await read(**query, **extra)
        assert answer.get("code") == code, answer
        assert "summaries" not in answer and "selected_interpretation" not in answer
        # Refused before any retained body was returned.
        assert read.bodies == [], read.bodies
        return answer

    # Cold: every day of the read window is built once, before the snapshot.
    first, last = derived_window(
        ArchiveQuery.model_validate({"action": "baseline", "timezone": "UTC", **query})
    )
    window = (last - first).days + 1
    assert await values(window) == [30, 20]
    assert await values(0) == [30, 20]
    # An older cache shape without its private scoped accounting: rebuilt once, before.
    async with sessions.begin() as session:
        for row in (await session.execute(select(DerivedDay))).scalars():
            row.result = {k: v for k, v in row.result.items() if k != "_scoped_input_members"}
    assert await values(window) == [30, 20]
    assert await values(0) == [30, 20]

    # A commit after preparation, before the snapshot: the read refuses, nothing built in it.
    async def late():
        await store(sessions, "steps", steps("late", 5, T0 + timedelta(hours=3)))
        read.after_prepare = None

    read.after_prepare = late
    await refused("inputs_changed_retry")
    assert read.builds == [0]
    assert await values(1) == [30, 25]

    # A continuation whose window drifted the same way: the cursor expires.
    first_page = await read(**query, limit=1)
    assert [row["value"] for row in first_page["summaries"]] == [30]

    async def later():
        await store(sessions, "steps", steps("later", 4, T0 + timedelta(hours=5)))
        read.after_prepare = None

    read.after_prepare = later
    await refused("stale_cursor", limit=1, cursor=first_page["next_cursor"])

    # A failed revision keeps its failure: the read neither rebuilds nor reads it.
    async def broken(*args, **kwargs):
        raise ValueError("synthetic-private-value 998877")

    await store(sessions, "steps", steps("failing", 6, T0 + timedelta(hours=7)))
    await build_range(
        sessions, earlier, DAY, "UTC", context=replace(context, build=broken), account_inputs=True
    )
    await refused(BUILD_FAILED)
    assert read.builds == [0]

    # An explicit basis without selected context: refused before any statement.
    engine = sessions.kw["bind"]
    seen: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        seen.append(statement)

    explicit = ArchiveQuery.model_validate(
        {"action": "baseline", "basis": "streams", "timezone": "UTC", **query}
    )
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with sessions() as session:
            answer = await interpret(session, explicit)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    assert answer["code"] == "selected_cache_unavailable" and seen == [], (answer, seen)


async def check_default_obeys_window_union_with_stale_projection_keys(
    sessions, monkeypatch, *, public=False
):
    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import canonical_daily
    from app.services.interpretation.interpretation_inputs import BudgetError

    replay = interpretation.daily_replay
    context = selected_build_context()
    hour = timedelta(hours=1)
    earlier = DAY - timedelta(days=1)
    dates = tuple(DAY - timedelta(days=offset) for offset in range(13, -1, -1))
    await store(
        sessions,
        "steps",
        steps("kept-30", 30, T0 - 20 * hour, T0 - 19 * hour),
        steps("moved-5", 7, T0 - 18 * hour, T0 - 17 * hour),
        steps("kept-20", 20, T0 + hour, T0 + 2 * hour),
        steps("moved-4", 9, T0 + 3 * hour, T0 + 4 * hour),
    )
    # Corrections move one input of each day four or five days ahead with an
    # unrepresentable count: normalization skips them, so their stale keys stay.
    await store(
        sessions,
        "steps",
        steps("moved-5", 10**100, T0 + timedelta(days=5), T0 + timedelta(days=5, hours=1)),
        steps("moved-4", 10**100, T0 + timedelta(days=4), T0 + timedelta(days=4, hours=1)),
    )
    async with sessions() as session:
        stale = {
            row.google_data_point_id: row.start_time
            for row in (await session.execute(select(Steps))).scalars()
        }
    assert {name.rsplit("/", 1)[1] for name in stale} == {
        "kept-30",
        "moved-5",
        "kept-20",
        "moved-4",
    }
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", 2)
    monkeypatch.setattr(replay, "MAX_INPUT_RECORDS", 2)
    await replay.prepare_window(sessions, dates, "UTC", context=context)
    async with sessions() as session:
        try:
            plan = await replay.plan_window(session, dates, "UTC", context=context)
        except BudgetError as exc:
            pytest.fail(f"the window refused instead of skipping the older scope: {exc}")
        # The retained stale keys still cost: two rows per day, the newest day admitted.
        assert len(plan.paid.get((DAY, "google.steps"), ())) == 2
        assert plan.skipped == {(earlier, "google.steps"): "input_budget_exceeded"}
        await replay.load_paid(session, plan)
        assert len(plan.documents) == 2
        window = await replay.replay_window(session, plan, context=context)
    book = window.books[DAY]
    [key] = [key for key in book.streams if key.metric == "steps"]
    assert daily_admission.admission_for(book, key, "scientific").exact == 20
    assert book.winners[DAY, "steps"].provider == "GOOGLE"
    assert daily_admission.admission_for(book, book.winners[DAY, "steps"], "selected").value == 20
    assert not [key for key in window.books[earlier].streams if key.metric == "steps"]
    if public:
        await _stale_keys_public(sessions, monkeypatch)


async def _stale_keys_public(sessions, monkeypatch):
    """The same window through the public reads: default and streams answer 20 on D from
    D's two paid bodies (one body statement, two decodes; the older day's stale keys cost
    and are refused, never attached), and selected refuses across its 14-day lookback."""
    decodes = _NamedDecodes(monkeypatch)
    read = _PublicRead(sessions, monkeypatch)
    for basis in (None, "streams"):
        decodes.names.clear()
        answer = await read(metric="steps", **({"basis": basis} if basis else {}))
        assert [row["value"] for row in answer["summaries"]] == [20], (basis, answer)
        assert len(read.bodies) == 1, read.bodies
        # Only D's two paid bodies are decoded, once each.
        assert sorted(decodes.names) == ["kept-20", "moved-4"], decodes.names
    selected = await read(metric="steps", basis="selected")
    assert selected["code"] == "input_budget_exceeded" and "summaries" not in selected
    # The refused lookback day withholds D's selected value: a value-free issue only.
    assert selected["selected_interpretation"]["cells"] == [
        {"date": str(DAY), "metric": "steps", "missing_reason": "input_budget_exceeded"}
    ], selected


async def _store_sixty_five_and_raw_only(sessions):
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(65)),
    )
    stats = await store(sessions, "steps", steps("raw-only", 10**100, T0 + timedelta(hours=5)))
    assert stats.normalized == 0
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    RawHealthData.id,
                    cast(RawHealthData.id, Text).label("native"),
                    cast(RawHealthData.raw_json, Text).label("retained"),
                )
            )
        ).all()
    # Independent cost: the native ID's text and the retained text, as UTF-8, per input.
    return {
        (RAW_TABLE, str(identifier)): len(native.encode()) + len(text.encode())
        for identifier, native, text in rows
    }


RAW_TABLE = RawHealthData.__tablename__


async def check_window_exact_credit_and_one_short(sessions, monkeypatch):
    from dataclasses import replace

    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.interpretation_inputs import BudgetError

    replay = interpretation.daily_replay
    assert callable(getattr(replay, "check_descriptors", None)), (
        "current candidates must be checked against the payments before any body"
    )
    context = selected_build_context()
    dates = (DAY,)
    costs = await _store_sixty_five_and_raw_only(sessions)
    total = sum(costs.values())
    assert len(costs) == 66
    print("Independent window cost", len(costs), "rows", total, "bytes")
    await replay.prepare_window(sessions, dates, "UTC", context=context)
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    async def window(rows, size):
        monkeypatch.setattr(replay, "MAX_INPUT_RECORDS", rows)
        monkeypatch.setattr(replay, "MAX_INPUT_BYTES", size)
        statements.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            async with sessions() as session:
                plan = await replay.plan_window(session, dates, "UTC", context=context)
                await replay.load_paid(session, plan)
                found = await replay.replay_window(session, plan, context=context)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        return plan, found, list(statements)

    plan, found, seen = await window(66, total)
    assert dict(plan.sizes) == costs
    assert plan.ledger.inputs == costs
    book = found.books[DAY]
    [key] = [key for key in book.streams if key.metric == "steps"]
    science = daily_admission.admission_for(book, key, "scientific")
    winner = daily_admission.admission_for(book, book.winners[DAY, "steps"], "selected")
    assert len(science.members) == 66 and len(winner.members) == 65
    assert len(body_statements(seen)) == 1
    for rows, size in ((65, total), (66, total - 1)):
        plan, found, seen = await window(rows, size)
        assert plan.skipped == {(DAY, "google.steps"): "input_budget_exceeded"}
        assert not plan.documents and not body_statements(seen)
        assert not [key for key in found.books[DAY].streams if key.metric == "steps"]
    await _check_public_exact_credit(sessions, monkeypatch, replay, total, observe, statements)
    # Either side changed: a missing or extra current member, a cost or a membership.
    monkeypatch.setattr(replay, "MAX_INPUT_RECORDS", 66)
    monkeypatch.setattr(replay, "MAX_INPUT_BYTES", total)
    async with sessions() as session:
        plan = await replay.plan_window(session, dates, "UTC", context=context)
        [members] = [found for (day, scope), found in plan.paid.items() if scope == "google.steps"]
        dropped = sorted(members)[0]
        phantom = (RAW_TABLE, str(UUID(int=7)))
        variants = {
            "extra current row": replace(
                plan, paid={**plan.paid, (DAY, "google.steps"): members - {dropped}}
            ),
            "phantom member": replace(
                plan,
                paid={**plan.paid, (DAY, "google.steps"): members | {phantom}},
                sizes={**plan.sizes, phantom: 100},
            ),
            "same identity, other cost": replace(
                plan, sizes={**plan.sizes, dropped: plan.sizes[dropped] + 1}
            ),
            "other day": replace(
                plan,
                paid={
                    **{k: v for k, v in plan.paid.items() if k != (DAY, "google.steps")},
                    (DAY - timedelta(days=1), "google.steps"): members,
                },
            ),
        }
        for label, variant in variants.items():
            statements.clear()
            event.listen(engine.sync_engine, "before_cursor_execute", observe)
            try:
                with pytest.raises(BudgetError, match="inputs_changed_retry"):
                    await replay.load_paid(session, variant)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", observe)
            assert not variant.documents and not body_statements(statements), label


async def _check_public_exact_credit(sessions, monkeypatch, replay, total, observe, statements):
    """The same boundary through the public default, streams and selected reads: at the
    exact fit one returned body statement answers; one row or one byte short no body is
    returned and the window's own refusal is the answer (selected: its value-free issue)."""
    engine = sessions.kw["bind"]
    # Prepare the whole lookback window first: every measured request is warm.
    for basis in (None, "streams", "selected"):
        await call(sessions, "baseline", metric="steps", **({"basis": basis} if basis else {}))
    for rows, size, fits in ((66, total, True), (65, total, False), (66, total - 1, False)):
        monkeypatch.setattr(replay, "MAX_INPUT_RECORDS", rows)
        monkeypatch.setattr(replay, "MAX_INPUT_BYTES", size)
        for basis in (None, "streams", "selected"):
            args = {"basis": basis} if basis else {}
            statements.clear()
            event.listen(engine.sync_engine, "before_cursor_execute", observe)
            try:
                answer = await call(sessions, "baseline", metric="steps", **args)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", observe)
            bodies = _returned_bodies(statements)
            if fits:
                values = [row["value"] for row in answer["summaries"]]
                # Scientific: 65 + 1e100 publishes as 1e100; selected: the 65 projected.
                assert values == ([65] if basis == "selected" else [1e100]), (basis, answer)
                assert len(bodies) == 1, (basis, len(bodies))
                continue
            assert not bodies, (rows, size, basis)
            if basis == "selected":
                cells = answer["selected_interpretation"]["cells"]
                assert {cell.get("missing_reason") for cell in cells} == {"input_budget_exceeded"}
            else:
                assert answer["code"] == "input_budget_exceeded", (basis, answer)


async def check_no_driver_json_or_extra_attachment_query(sessions, monkeypatch):
    from app.services import interpretation
    from app.services.dashboard_views import selected_build_context

    replay = interpretation.daily_replay
    context = selected_build_context()
    settings, dates = await _replay_google_scenario(sessions)
    del settings
    await replay.prepare_window(sessions, dates, "UTC", context=context)
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    decodes = _BodyDecodes(monkeypatch, "synthetic/")
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with sessions() as session:
            plan = await replay.plan_window(session, dates, "UTC", context=context)
            await replay.load_paid(session, plan)
            await replay.replay_window(session, plan, context=context)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    raw_inputs = {identity for identity in plan.sizes if identity[0] == RAW_TABLE}
    # One body statement, one exact decode per distinct paid input, no driver JSON.
    assert len(body_statements(statements)) == 1
    assert len(decodes.calls) == len(raw_inputs) == len(plan.documents)
    assert all(call == {"retain_wire_types": True} for call in decodes.calls)
    assert not [
        s for s in statements if any(n in s for n in ("step_json", "sleep_json", "summary_json"))
    ]
    assert not [
        s for s in statements if "raw_health_data.raw_json AS raw_health_data_raw_json" in s
    ]


async def _drift_apple_rest_added(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest

    # A later resting sample on D would win "last eligible rest" there.
    await ingest(sessions, quantity("RestingHeartRate", 50, "count/min", T0 + timedelta(hours=10)))


async def _drift_apple_rest_moved(sessions):
    from app.models.health import RestingHeartRate

    # The same row, the same byte cost, moved from D (paid there) to D+1 (paid empty).
    async with sessions.begin() as session:
        await session.execute(
            update(RestingHeartRate)
            .where(
                RestingHeartRate.provider == "APPLE",
                RestingHeartRate.timestamp == T0 + timedelta(hours=9),
            )
            .values(timestamp=T0 + timedelta(hours=33))
        )


async def _drift_apple_steps_added(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest

    hour = timedelta(hours=1)
    await ingest(sessions, quantity("StepCount", 40, "count", T0 + 12 * hour, T0 + 13 * hour))


async def _drift_apple_sleep_added(sessions):
    from apple_norm_records import sleep as apple_sleep
    from test_apple_readers import ingest

    hour = timedelta(hours=1)
    # A fragment joining the night that wakes on D+1.
    await ingest(sessions, apple_sleep("AsleepCore", T0 + 21 * hour, T0 + 22 * hour))


async def _drift_garmin_sleep_added(sessions):
    from uuid import UUID as Key

    from support.daily_validity_sleep import projection

    hour = timedelta(hours=1)
    async with sessions.begin() as session:
        row = projection(
            "garmin-second-night",
            T0 + 18 * hour,
            T0 + 23 * hour,
            provider="GARMIN",
            duration_seconds=18000,
            awake_seconds=600,
            source_record_id="sleep:garmin-second-night",
        )
        row.id = Key(int=9)
        session.add(row)


async def _drift_demo_rest_added(sessions):
    from app.models.health import RestingHeartRate

    before = DAY - timedelta(days=1)
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider="DEMO",
                google_data_point_id="demo-rest-before",
                source_record_id=f"resting-heart-rate:{before}",
                timestamp=T0 - timedelta(days=1),
                bpm=53,
            )
        )


DIRECT_DRIFTS = {
    "apple-rest-added": ("apple", _drift_apple_rest_added),
    # Apple's rest is refused on D+1 and paid on D: a scope refused on another date still
    # compares its current candidates on the dates it paid for.
    "apple-rest-partial": ("refused", _drift_apple_rest_added),
    "apple-rest-moved": ("apple", _drift_apple_rest_moved),
    "apple-steps-added": ("apple", _drift_apple_steps_added),
    "apple-sleep-added": ("apple", _drift_apple_sleep_added),
    "garmin-sleep-added": ("garmin-demo", _drift_garmin_sleep_added),
    "demo-rest-added": ("garmin-demo", _drift_demo_rest_added),
}
# A moved row keeps its identity and byte cost: only the per-date membership sees it.
_MOVED = {"apple-rest-moved"}


async def check_direct_replay_reads_only_paid_inputs(sessions, monkeypatch, drift):
    """A direct row the window did not pay for (added, or moved to another date after
    planning) never reaches the replay. The range-level candidate comparison refuses
    first; with it removed, the paid-ID bound in SQL still keeps an added row out (the
    book equals the control built before the change) and the per-date membership check
    refuses a moved one."""
    from app.services.dashboard_views import selected_build, selected_build_context
    from app.services.interpretation import canonical_daily
    from app.services.interpretation.daily_replay import load_paid, plan_window, replay_window
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    scenario, change = DIRECT_DRIFTS[drift]
    settings, dates = await REPLAY_SCENARIOS[scenario](sessions)
    context = selected_build_context(settings)
    with pytest.MonkeyPatch.context() as patch:
        if scenario in REPLAY_ROW_LIMITS:
            patch.setattr(canonical_daily, "MAX_INPUT_RECORDS", REPLAY_ROW_LIMITS[scenario])
        await build_range(
            sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True
        )
        async with sessions() as session:
            native = await native_books(context, dates, "UTC")(session)
    plans = []
    async with sessions() as session:
        plans.append(await plan_window(session, dates, "UTC", context=context))
    async with sessions() as session:
        plans.append(await plan_window(session, dates, "UTC", context=context))
    if drift == "apple-rest-partial":
        # The scope is refused on D+1 and paid on D, where the drift lands.
        assert (_D2, "apple.resting_bpm") in plans[0].skipped
        assert (_D1, "apple.resting_bpm") in plans[0].paid
    await change(sessions)

    async def replay(plan):
        async with sessions() as session:
            await load_paid(session, plan)
            return await replay_window(session, plan, context=context)

    with pytest.raises(BudgetError, match="inputs_changed_retry"):
        await replay(plans[0])

    async def unchecked(*_args):
        return None

    monkeypatch.setattr(selected_build, "_check_direct_candidates", unchecked)
    if drift in _MOVED:
        with pytest.raises(BudgetError, match="inputs_changed_retry"):
            await replay(plans[1])
    else:
        assert_same_books(native, (await replay(plans[1])).books)


# Oct 31 2009 in Goose Bay: the clock returns from 00:01 ADT on Nov 1 to 23:01 AST, so
# [03:01, 04:00) UTC on Nov 1 still has the local date Oct 31 (its exceptional wake range,
# after the first local midnight that ends the standard window).
SPLIT_ZONE, SPLIT_DAY = "America/Goose_Bay", date(2009, 10, 31)
# An unknown Google platform: the selected cell names it by its emitted OTHER alias.
OTHER_WATCH = {"platform": "EXAMPLE WATCH", "device": {"displayName": "Synthetic watch"}}


def _source(source):
    return {"source": source} if source else {}


def _choice_spans(split, duplicate, other):
    """(day, zone, platform, {name: (start, end, minutes asleep)}) of the choice window: the
    rule's main (night, 14400 s) and a nap (3600 s) waking on the same local date."""
    hour = timedelta(hours=1)
    if split:
        night = datetime(2009, 10, 31, 5, tzinfo=UTC)
        nap = datetime(2009, 11, 1, 2, 30, tzinfo=UTC)
        spans = {"night": (night, night + 5 * hour, 240), "nap": (nap, nap + hour, 60)}
        day, zone, source = SPLIT_DAY, SPLIT_ZONE, OTHER_WATCH
    else:
        spans = {
            "night": (T0 + hour, T0 + 6 * hour, 240),
            "nap": (T0 + 13 * hour, T0 + 15 * hour, 60),
        }
        day, zone, source = DAY, "UTC", OTHER_WATCH if other else None
    if duplicate:
        # A second record of the same span: two sessions with one session key.
        spans["nap-twin"] = spans["nap"]
    # A choice addressing no listed session (its end differs by one minute).
    night_start, night_end, _ = spans["night"]
    ghosts = {"ghost": (night_start, night_end + timedelta(minutes=1), 0)}
    return day, zone, source, spans, ghosts


async def _choice_window(
    sessions, *, events, split=False, duplicate=False, other=False, walk=False, dates=None
):
    """Two Google sleep inputs waking on one date: the rule's main (night, 14400 s) and a
    nap (3600 s). ``events``: (session name, action) in event order; the last one of the
    scope wins and every earlier one loses. ``split`` puts the nap's wake in the repeated
    hour of a midnight rollback under an unknown (OTHER) platform."""
    from app.models.sleep_choices import SleepMainChoiceEvent
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import build_range

    other = other or split
    day, zone, source, spans, ghosts = _choice_spans(split, duplicate, other)
    await store(
        sessions,
        "sleep",
        *(
            sleep(name, start, end, summary={"minutesAsleep": minutes}, **_source(source))
            for name, (start, end, minutes) in spans.items()
        ),
    )
    if walk:
        start = spans["night"][0]
        await store(sessions, "steps", steps("walk", 30, start, start + timedelta(hours=1)))
    context = selected_build_context()
    async with sessions() as session:
        built = await context.build(session, day, zone)
    cell = built.selected["sleep_seconds"].selected
    if not split:
        assert built.sleep.main_by == "rule" and len(built.sleep.sessions) == 2 + duplicate
    native = "EXAMPLE WATCH" if other else cell.source
    assert cell.source.startswith("OTHER.") == other
    [method] = {row.method_version for row in built.sleep.sessions}
    if events:
        async with sessions.begin() as session:
            for name, action in events:
                start, end, _ = (spans | ghosts)[name]
                session.add(
                    SleepMainChoiceEvent(
                        provider=cell.provider,
                        # Choices address the native source, never the emitted alias.
                        source=native,
                        method=method,
                        start_time=start,
                        end_time=end,
                        action=action,
                    )
                )
    dates = dates or (day,)
    # The build sees the events before the read (an event invalidates its day).
    await build_range(sessions, dates[0], dates[-1], zone, context=context, account_inputs=True)
    return context, day, zone, dates


async def _staged_sleep_oracle(sessions, context, dates, zone):
    """The staged cache answer each replayed day must equal: the cached day, its
    exceptional wake projection (``project_sleep``) and its roles from the latest choices
    (``sleep_choices``), as the public sleep consumers assemble it."""
    from app.services.interpretation.derived import daily_cache_read

    async with sessions() as session:
        cache = await daily_cache_read(session, dates[0], dates[-1], zone, context=context)
        items = cache.items(session, account_inputs=True)
        days = []
        try:
            async for item in items:
                days.append(item)
        finally:
            await items.aclose()
        cached = {
            date.fromisoformat(item["date"]): {row[1] for row in item["input_members"]}
            for item in days
        }
        for index, item in enumerate(days):
            budget = DailyInputBudget(10_000, 10_000_000)
            days[index] = await context.project_sleep(session, item, zone, budget)
        await context.sleep_choices(session, {"timezone": zone, "days": days})
    sleep_days = {date.fromisoformat(item["date"]): item["result"]["sleep"] for item in days}
    return sleep_days, cached


def _assert_replayed_sleep(replayed, cached):
    sessions = {row["key"]: row["value"] for row in cached["sessions"]}
    assert dict(replayed.sessions) == sessions
    assert (replayed.main_key, replayed.main_by, replayed.choice_stale) == (
        cached["main_session_key"],
        cached["main_by"],
        cached["choice_stale"],
    )


_MAIN = "main"
_CHOSEN = (("night", _MAIN), ("nap", _MAIN))
# case -> _choice_window arguments; "split" implies the unknown (OTHER) platform.
WAKE_CHOICE_FIXTURES = {
    "chosen": {"events": _CHOSEN},
    "other": {"events": _CHOSEN, "other": True},
    "witnessless": {"events": _CHOSEN, "other": True},
    "ordinary": {"events": ()},
    "lookup-failure": {"events": _CHOSEN},
    "split": {"events": _CHOSEN, "split": True},
    "walk": {"events": _CHOSEN, "split": True, "walk": True},
    "reset": {"events": (("nap", _MAIN), ("nap", "auto"))},
    "stale": {"events": (("ghost", _MAIN),)},
    "duplicate": {"events": (("nap", _MAIN),), "duplicate": True},
    "shared": {
        "events": _CHOSEN,
        "split": True,
        "dates": (SPLIT_DAY, SPLIT_DAY + timedelta(days=1)),
    },
}
WAKE_CHOICE_CASES = (
    "chosen-2",
    "chosen-3",
    "other-3",
    "witnessless-3",
    "ordinary-2",
    "lookup-failure-2",
    "split-1",
    "split-2",
    "split-3",
    "walk-4",
    "reset-3",
    "stale-3",
    "duplicate-4",
    "shared-3",
)


async def _drop_cached_sleep_witnesses(sessions, day):
    """The cached winner is only a claim: its emitted OTHER alias addresses the choice
    lookup through the cached Google sleep metadata, never through its witness IDs."""
    from app.models.derived import DerivedDay

    async with sessions.begin() as session:
        row = await session.scalar(select(DerivedDay).where(DerivedDay.day == day))
        result = loads(dumps(row.result))
        assert result["selected"]["sleep_seconds"]["selected"]["source"].startswith("OTHER.")
        result["selected"]["sleep_seconds"]["evidence"]["ids"] = []
        row.result = result


async def _failing_choice_lookup(session, _scopes):
    """A real failing statement inside the lookup's savepoint (no such column)."""
    await session.execute(text("SELECT no_such_column FROM sleep_main_choice_events"))
    raise AssertionError("the failing lookup statement must raise")


async def check_wake_projection_event_spends_same_window_budget(sessions, monkeypatch, case):
    """The winning choice is one more input of its day's winning sleep scope, charged
    before admission: too few rows refuse the indivisible group (no body, no roles), one
    more admits it with exactly one user main of 3600 s. The losing event costs nothing.
    Without an event, or when the event lookup fails (a real statement failure inside its
    savepoint, after which the outer read continues), two rows suffice. A split wake range
    under an unknown platform is projected and replayed through its exceptional range;
    a reset, a stale choice and duplicate session keys keep the rule's main; an input
    shared by an ordinary and an exceptional occurrence is transferred and decoded once.
    Every replayed day equals the staged cache answer."""
    import inspect

    from app.models.sleep_choices import CHOICE_TABLE
    from app.services.dashboard_views import selected_build
    from app.services.interpretation import daily_replay

    assert "sleep_choices" in inspect.signature(daily_replay.plan_window).parameters, (
        "a selected sleep window must stage its winning choice before admission"
    )
    kind, rows = case.rsplit("-", 1)
    fixture = WAKE_CHOICE_FIXTURES[kind]
    duplicate = fixture.get("duplicate", False)
    context, day, zone, dates = await _choice_window(sessions, **fixture)
    if kind == "witnessless":
        await _drop_cached_sleep_witnesses(sessions, day)
    oracle, cached = await _staged_sleep_oracle(sessions, context, dates, zone)
    if kind == "lookup-failure":
        monkeypatch.setattr(selected_build, "latest_choice_events", _failing_choice_lookup)
    monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", int(rows))
    scope = "google.sleep_seconds"
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    decodes = _BodyDecodes(monkeypatch, "synthetic/")
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with sessions() as session:
            plan = await daily_replay.plan_window(
                session, dates, zone, context=context, sleep_choices=True
            )
            planned = len(statements)
            await daily_replay.load_paid(session, plan)
            window = await daily_replay.replay_window(session, plan, context=context)
            replayed = len(statements)
            # The outer read stays usable after the failed lookup's savepoint.
            await daily_replay.verify_window(session, plan, context=context)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    # The verification compares stored text in the database and returns no body.
    staging, statements = statements[:planned], statements[planned:replayed]
    exceptional = kind in {"split", "walk", "shared"}
    if not exceptional:
        # An ordinary window stages nothing: no body before its load.
        assert not body_statements(staging)
    else:
        # One descriptor batch over the exact exceptional ranges of every staged date
        # (two dates in "shared"), never a preflight per date.
        assert len([s for s in staging if "staged_wakes" in s]) == 1
    choices = [i for i in plan.paid.get((day, scope), ()) if i[0] == CHOICE_TABLE]
    if kind == "walk":
        # The staged date replaces only its sleep occurrences: its steps keep the cached
        # payment (one input of 30 on Oct 31), replayed into the sealed book.
        assert (day, "google.steps") in plan.paid
        [walk] = plan.paid[day, "google.steps"]
        assert plan.occurrences("google.steps", walk[1]) == (day,)
        [steps_key] = [key for key in window.books[day].streams if key.metric == "steps"]
        assert daily_admission.admission_for(window.books[day], steps_key, "scientific").exact == 30
    if int(rows) < 3 and kind in {"chosen", "split"}:
        # The indivisible group is refused whole (by its exceptional preflight at one
        # row, by the window at two): no paid ID, no body, no session, no role.
        assert plan.skipped == {(day, scope): "input_budget_exceeded"}
        assert (day, scope) not in plan.paid and not plan.choices
        assert plan.raw_ids(scope) == () and not body_statements(statements)
        # A failed exceptional preflight returns no body at all; a later window refusal
        # does no further work for the group (its staged documents are dropped).
        assert len(body_statements(staging)) == (case == "split-2")
        assert not plan.documents
        assert window.sleep[day].sessions == () and window.sleep[day].main_key is None
        return
    assert (day, scope) in plan.paid and not plan.skipped
    expected = 3 if duplicate else 2
    # One returned body statement for the paid sleep documents, however many occurrences:
    # in the exceptional staging (which hands its documents to the plan) or in the load.
    assert len(plan.raw_ids(scope)) == expected
    assert len(body_statements(staging)) == exceptional
    # The walk's step input is an ordinary payment of the same date: the load transfers
    # only that one.
    assert len(body_statements(statements)) == (not exceptional or kind == "walk")
    # Each paid document is decoded exactly once across the staging and the load.
    assert len(decodes.calls) == len(plan.documents) == expected + (kind == "walk")
    sleep_day = window.sleep[day]
    assert sleep_day.state == "listed" and sorted(s for _, s in sleep_day.sessions) == sorted(
        [14400.0] + [3600.0] * (expected - 1)
    )
    if kind == "lookup-failure":
        assert not choices and not plan.choices
        assert (sleep_day.main_by, dict(sleep_day.sessions)[sleep_day.main_key]) == (
            "rule",
            14400.0,
        )
        return
    for current in dates:
        _assert_replayed_sleep(window.sleep[current], oracle[current])
    if kind in {"chosen", "other", "witnessless", "split", "walk", "shared"}:
        [winner] = plan.choices.values()
        # Only the latest event is charged, at its exact canonical size; the losing one
        # (an earlier event of the same scope) costs nothing.
        assert choices == [(CHOICE_TABLE, str(winner.read.event_id))]
        assert plan.sizes[choices[0]] == winner.read.size
        assert len(plan.ledger.inputs) == 3 + (kind == "walk")
        assert (sleep_day.main_by, dict(sleep_day.sessions)[sleep_day.main_key]) == (
            "user",
            3600.0,
        )
    elif kind == "ordinary":
        assert not choices and not plan.choices
        assert (sleep_day.main_by, sleep_day.choice_stale) == ("rule", False)
    else:
        # reset: the latest event is an "auto" reset; stale and duplicate: the chosen key
        # names no single listed session. Each latest event is still paid with its group.
        assert len(choices) == 1 and len(plan.choices) == 1
        assert sleep_day.main_by == "rule"
        assert dict(sleep_day.sessions)[sleep_day.main_key] == 14400.0
        assert sleep_day.choice_stale == (kind != "reset")
    if kind == "shared":
        # The nap wakes in the repeated hour: Nov 1's ordinary cached build paid it (its
        # wake lies in Nov 1's civil window), Oct 31's exceptional projection pays it on
        # its local wake date. The staged dates keep one occurrence and one transfer.
        [nap] = [i for i, d in plan.documents.items() if d.document["name"].endswith("/nap")]
        assert nap[1] in cached[dates[1]] and plan.occurrences(scope, nap[1]) == (day,)
        assert window.sleep[dates[1]].sessions == ()


# drift -> (verify_window refuses, outcome of the verifying load_inputs(plan, verify=True)):
# "refuse" (a memoized document no longer equals its stored text), "differs" (the
# recomputed fingerprint over fresh metadata, decisions and flags changed) or "same" (the
# paid set and its facts are unchanged: the revision and descriptor checks own it).
SNAPSHOT_FENCES = {
    "none": (False, "same"),
    "same-length-text": (True, "refuse"),
    "hash-only": (True, "refuse"),
    "quarantined": (True, "refuse"),
    "new-row": (True, "same"),
    "revision": (True, "same"),
    "device": (False, "differs"),
    "mark-unmark": (False, "differs"),
}
# Facts outside the raw signature: a direct candidate (an Apple resting sample) and a
# newer choice event, each added after the replay; only the window verification sees them.
_FACT_DRIFTS = ("direct-added", "choice-added")
SNAPSHOT_DRIFTS = (*SNAPSHOT_FENCES, *_FACT_DRIFTS)


async def _fence_facts(sessions, drift):
    from app.models.derived import DerivedDay
    from app.models.sleep_choices import SleepMainChoiceEvent
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    if drift == "direct-added":
        settings, dates = await _replay_apple_scenario(sessions)
        context = selected_build_context(settings)
        await build_range(
            sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True
        )
        zone, choices = "UTC", False
    else:
        context, _, zone, dates = await _choice_window(sessions, events=_CHOSEN)
        choices = True
    async with sessions() as session:
        plan = await daily_replay.plan_window(
            session, dates, zone, context=context, sleep_choices=choices
        )
        await daily_replay.load_paid(session, plan)
        await daily_replay.replay_window(session, plan, context=context)
        if drift == "direct-added":
            await _drift_apple_rest_added(sessions)
        else:
            async with sessions.begin() as writer:
                night = await writer.scalar(
                    select(SleepMainChoiceEvent).order_by(SleepMainChoiceEvent.id)
                )
                writer.add(
                    SleepMainChoiceEvent(
                        provider=night.provider,
                        source=night.source,
                        method=night.method,
                        start_time=night.start_time,
                        end_time=night.end_time,
                        action="main",
                    )
                )
        async with sessions.begin() as writer:
            # The invalidation lags: every day still looks current at its planned revision.
            for day in dates:
                await writer.execute(
                    update(DerivedDay)
                    .where(DerivedDay.day == day)
                    .values(revision=plan.revisions[day], built_revision=plan.revisions[day])
                )
        with pytest.raises(BudgetError, match="inputs_changed_retry"):
            await daily_replay.verify_window(session, plan, context=context)


# Drifts the archive's invalidation does not reach in this snapshot.
_LAGGING = {"same-length-text", "hash-only", "quarantined", "device", "mark-unmark"}


async def _snapshot_drift(sessions, drift, identifier, measurement):
    from derived_records import BAND, REGISTRY, store_records

    from app.models.derived import DerivedDay
    from app.models.identity_tables import RawSourceDevice
    from app.models.manual_flags import ManualMeasurementFlagEvent

    raw = RawHealthData
    async with sessions.begin() as session:
        if drift == "same-length-text":
            # Same byte length, same payload hash: only the stored text differs.
            text_value = await session.scalar(
                select(cast(raw.raw_json, Text)).where(raw.id == identifier)
            )
            changed = text_value.replace("synthetic/steps/m-0", "synthetic/steps/m-9", 1)
            assert changed != text_value and len(changed) == len(text_value)
            await session.execute(
                update(raw).where(raw.id == identifier).values(raw_json=loads(changed))
            )
        elif drift == "hash-only":
            await session.execute(
                update(raw).where(raw.id == identifier).values(payload_hash="0" * 64)
            )
        elif drift == "quarantined":
            # Raw rows are append-only; a paid row leaves the eligible set instead.
            await session.execute(
                update(raw).where(raw.id == identifier).values(is_quarantined=True)
            )
        elif drift == "new-row":
            await store_records(
                session, REGISTRY["steps"], [steps("m-late", 4, T0 + timedelta(hours=9))]
            )
        elif drift == "revision":
            await session.execute(update(DerivedDay).values(revision=DerivedDay.revision + 1))
        elif drift == "device":
            # A device decision for the paid rows' source: same bodies, new continuity.
            session.add(
                RawSourceDevice(
                    data_type="steps",
                    fingerprint=payload_hash(BAND),
                    device="d" * 64,
                    decided_at=T0,
                )
            )
        elif drift == "mark-unmark":
            # Append-only flag history: the effective state returns, the history does not.
            for action in ("mark", "unmark"):
                session.add(
                    ManualMeasurementFlagEvent(
                        measurement_id=measurement, flag="test", action=action
                    )
                )


async def _signature_reads(sessions, session, plan, statements):
    """The first signature read after planning, taken from the memo, and its control: the
    original explicit-ID read of the same paid IDs in a fresh session."""

    from app.services.interpretation import interpretation_inputs

    assert hasattr(interpretation_inputs, "PaidLoad"), (
        "both signature reads must take the window's plan; the second verifies it"
    )
    before = len(statements)
    first = await interpretation_inputs.load_inputs(
        session, {"steps"}, manual=True, dates=DATES, raw_ids=PaidLoad(plan)
    )
    # No statement returns a retained body: the documents are the memo's.
    assert not [s for s in statements[before:] if re.search(r"SELECT[^(]*raw_json", s)]
    async with sessions() as other:
        control = await interpretation_inputs.load_inputs(
            other, {"steps"}, manual=True, dates=DATES, raw_ids=set(plan.paid_raw_ids())
        )
    assert first.fingerprint == control.fingerprint
    assert [(r.id, r.raw_json) for r in first.rows] == [(r.id, r.raw_json) for r in control.rows]
    assert all(
        row.raw_json is plan.documents[RAW_TABLE, str(row.id)].document for row in first.rows
    )
    return first


async def check_snapshot_fence_and_both_fingerprints(sessions, drift):
    """The verifying reads after replay, before publication. The first signature read
    after planning takes the paid documents from the memo (same IDs, same fingerprint as
    the original explicit-ID read, no body). Each drift between the reads is refused by
    the window verification (revisions, descriptors, documents) or by the verifying
    signature read (memo against stored text, then the fingerprint recomputed over fresh
    metadata, eligibility, device decisions and flags); the clean window verifies with
    one boolean per paid ID and no second body."""
    from app.models.manual import ManualMeasurement
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay, interpretation_inputs
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    assert callable(getattr(daily_replay, "verify_window", None)), (
        "a replayed window must be verified in its own snapshot before publication"
    )
    if drift in _FACT_DRIFTS:
        await _fence_facts(sessions, drift)
        return
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"m-{i}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(3)),
    )
    async with sessions.begin() as session:
        measurement = ManualMeasurement(
            metric="weight", value=Decimal("70.5"), measured_at=T0 + timedelta(hours=7)
        )
        session.add(measurement)
    context = selected_build_context()
    await build_range(sessions, DAY, DAY, "UTC", context=context, account_inputs=True)
    engine = sessions.kw["bind"]
    statements: list[str] = []
    refused, outcome = SNAPSHOT_FENCES[drift]

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    async with sessions() as session:
        plan = await daily_replay.plan_window(session, (DAY,), "UTC", context=context)
        await daily_replay.load_paid(session, plan)
        window = await daily_replay.replay_window(session, plan, context=context)
        assert window.books[DAY].streams
        [identifier] = [
            found.native
            for found in plan.documents.values()
            if found.document["name"] == "synthetic/steps/m-0"
        ]
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            first = await _signature_reads(sessions, session, plan, statements)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        await _snapshot_drift(sessions, drift, identifier, measurement.id)
        if drift in _LAGGING:
            # The archive's invalidation has not reached this snapshot: the day still
            # looks current at its planned revision, so only the document check sees it.
            from app.models.derived import DerivedDay

            async with sessions.begin() as writer:
                await writer.execute(
                    update(DerivedDay).values(
                        revision=plan.revisions[DAY], built_revision=plan.revisions[DAY]
                    )
                )
        statements.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            if refused:
                with pytest.raises(BudgetError, match="inputs_changed_retry"):
                    await daily_replay.verify_window(session, plan, context=context)
            else:
                await daily_replay.verify_window(session, plan, context=context)
            if outcome == "refuse":
                with pytest.raises(BudgetError, match="inputs_changed_retry"):
                    await interpretation_inputs.load_inputs(
                        session,
                        {"steps"},
                        manual=True,
                        dates=DATES,
                        raw_ids=PaidLoad(plan, verify=True),
                    )
            else:
                second = await interpretation_inputs.load_inputs(
                    session,
                    {"steps"},
                    manual=True,
                    dates=DATES,
                    raw_ids=PaidLoad(plan, verify=True),
                )
                assert (second.fingerprint == first.fingerprint) == (outcome == "same")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
    # No verifying statement returns a body.
    assert statements and not [
        s for s in body_statements(statements) if re.search(r"SELECT[^(]*raw_json", s)
    ]


async def check_no_unbounded_replay_or_failed_scope_leak(sessions, monkeypatch):
    """Entry bounds before any SQL at every window helper; a refused occurrence leaks no
    term through an ID paid on its neighbour; cancellation midway through the paid load
    leaves a clean next request."""
    import asyncio

    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay
    from app.services.interpretation.daily_replay import WindowPlan
    from app.services.interpretation.interpretation_inputs import BudgetError
    from app.services.readers import DailyInputBudget

    context = selected_build_context()
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    long = tuple(DAY + timedelta(days=offset) for offset in range(367))
    gap = (DAY, DAY + timedelta(days=2))
    forged = WindowPlan(long, "UTC", {}, DailyInputBudget(1, 1), {}, {})
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        for dates in (long, gap, ()):
            with pytest.raises(BudgetError, match="invalid_query"):
                await daily_replay.prepare_window(sessions, dates, "UTC", context=context)
            async with sessions() as session:
                with pytest.raises(BudgetError, match="invalid_query"):
                    await daily_replay.plan_window(session, dates, "UTC", context=context)
        async with sessions() as session:
            for helper in (daily_replay.load_paid, daily_replay.verify_window):
                with pytest.raises(BudgetError, match="invalid_query"):
                    await (
                        helper(session, forged, context=context)
                        if helper is daily_replay.verify_window
                        else helper(session, forged)
                    )
            with pytest.raises(BudgetError, match="invalid_query"):
                await daily_replay.replay_window(session, forged, context=context)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    assert statements == []

    # One input paid on D-1 and refused on D publishes nothing on D.
    settings, dates = await _replay_refused_scenario(sessions)
    context = selected_build_context(settings)
    from app.services.interpretation import canonical_daily
    from app.services.interpretation.derived import build_range

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(canonical_daily, "MAX_INPUT_RECORDS", REPLAY_ROW_LIMITS["refused"])
        await build_range(
            sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True
        )
    async with sessions() as session:
        plan = await daily_replay.plan_window(session, dates, "UTC", context=context)
        [crossing] = plan.raw_ids("google.steps")
        await daily_replay.load_paid(session, plan)
        window = await daily_replay.replay_window(session, plan, context=context)
    assert (_D1, "google.steps") in plan.skipped
    assert not [
        key
        for key in window.books[_D1].streams
        if (key.provider, key.metric) == ("GOOGLE", "steps")
    ]
    assert plan.occurrences("google.steps", crossing) == (_D0,)

    # Cancellation midway through the paid load, then a clean fresh request.
    calls = []
    original = daily_replay.exact_json_loads

    def cancelling(text, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise asyncio.CancelledError
        return original(text, **kwargs)

    async with sessions() as session:
        plan = await daily_replay.plan_window(session, dates, "UTC", context=context)
        assert len(plan.raw_ids("google.rest_bpm") + plan.raw_ids("google.resting_bpm")) >= 2
        with monkeypatch.context() as patch:
            patch.setattr(daily_replay, "exact_json_loads", cancelling)
            with pytest.raises(asyncio.CancelledError):
                await daily_replay.load_paid(session, plan)
    async with sessions() as session:
        plan = await daily_replay.plan_window(session, dates, "UTC", context=context)
        await daily_replay.load_paid(session, plan)
        again = await daily_replay.replay_window(session, plan, context=context)
        await daily_replay.verify_window(session, plan, context=context)
    assert_same_books(window.books, again.books)


# A two-connection snapshot proof on PostgreSQL (SQLite ordering and injected drift cannot
# certify MVCC). Each change writes version k of the archive: 61 is prepared, 62 commits
# after preparation but before the reader's first snapshot-taking statement (the old read
# must be refused), 63 commits after the snapshot is acquired (the whole old answer must
# stay coherent at 62), a fresh preparation then sees 63, and 64 rotates once more.
MVCC_CHANGES = ("same-size", "growth", "deletion", "choice", "normalized")
_MVCC_VERSIONS = (61, 62, 63, 64)


async def _mvcc_write(sessions, change, version):
    """Commit version ``version`` on its own connection; return the independent readback
    of the committed fact (read on a third connection after the commit)."""
    from app.core.timeutil import as_utc
    from app.models.sleep_choices import SleepMainChoiceEvent

    if change == "choice":
        async with sessions.begin() as writer:
            night = await writer.scalar(
                select(SleepMainChoiceEvent).order_by(SleepMainChoiceEvent.id)
            )
            # Odd versions choose the nap, even versions the night (one hour, five hours).
            nap = version % 2 == 1
            spans = {True: (T0 + timedelta(hours=13), T0 + timedelta(hours=15))}
            start, end = spans.get(nap, (night.start_time, night.end_time))
            writer.add(
                SleepMainChoiceEvent(
                    provider=night.provider,
                    source=night.source,
                    method=night.method,
                    start_time=start,
                    end_time=end,
                    action="main",
                )
            )
        async with sessions() as reader:
            latest = await reader.scalar(
                select(SleepMainChoiceEvent.end_time).order_by(SleepMainChoiceEvent.id.desc())
            )
        return as_utc(latest) == end
    if change == "normalized":
        return await _mvcc_normalized(sessions, version)
    pad = {"pad": "x" * (10 * (version - 60))} if change == "growth" else {}
    name = f"v{version}" if change == "deletion" else "a"
    async with sessions() as writer, writer.begin():
        await _store_rest(writer, summary(REST, name, DAY, beatsPerMinute=version, **pad))
        if change == "deletion" and version > _MVCC_VERSIONS[0]:
            previous = summary(REST, f"v{version - 1}")["name"]
            await writer.execute(
                update(RawHealthData)
                .where(RawHealthData.google_data_point_id == previous)
                .values(source_deleted_at=T0)
            )
    async with sessions() as reader:
        values = (
            await reader.scalars(
                select(cast(RawHealthData.raw_json, Text)).where(
                    RawHealthData.data_type == REST, RawHealthData.source_deleted_at.is_(None)
                )
            )
        ).all()
    return any(f'"beatsPerMinute": {version}' in value for value in values)


async def _mvcc_normalized(sessions, version):
    """A new step input of ``version`` steps arrives and the previous version's normalized
    row leaves the eligible set (quarantined), in one committed transaction."""
    from derived_records import REGISTRY, store_records

    start = T0 + timedelta(hours=8)
    async with sessions() as writer, writer.begin():
        record = steps(f"v{version}", version, start, start + timedelta(hours=1))
        await store_records(writer, REGISTRY["steps"], [record])
        if version > _MVCC_VERSIONS[0]:
            previous = steps(f"v{version - 1}")["name"]
            await writer.execute(
                update(Steps)
                .where(Steps.google_data_point_id == previous)
                .values(is_quarantined=True)
            )
    async with sessions() as reader:
        eligible = (
            await reader.scalars(
                select(Steps.google_data_point_id).where(Steps.is_quarantined.is_(False))
            )
        ).all()
    return eligible == [steps(f"v{version}")["name"]]


async def _store_rest(session, record):
    from derived_records import REGISTRY, store_records

    await store_records(session, REGISTRY[REST], [record])


async def _mvcc_answer(session, context, change):
    """The reader's whole answer in its snapshot: plan, load, replay, both signature reads
    and the window verification; the selected rest or the main sleep seconds."""
    from app.services.interpretation import daily_replay, interpretation_inputs

    plan = await daily_replay.plan_window(
        session, (DAY,), "UTC", context=context, sleep_choices=change == "choice"
    )
    await daily_replay.load_paid(session, plan)
    window = await daily_replay.replay_window(session, plan, context=context)
    kinds = {"sleep"} if change == "choice" else {"steps"} if change == "normalized" else {REST}
    first = await interpretation_inputs.load_inputs(
        session, kinds, dates=DATES, raw_ids=PaidLoad(plan)
    )
    second = await interpretation_inputs.load_inputs(
        session, kinds, dates=DATES, raw_ids=PaidLoad(plan, verify=True)
    )
    await daily_replay.verify_window(session, plan, context=context, documents=False)
    assert first.fingerprint == second.fingerprint
    if change == "choice":
        sleep_day = window.sleep[DAY]
        return dict(sleep_day.sessions)[sleep_day.main_key]
    book = window.books[DAY]
    winner = book.winners[DAY, "steps" if change == "normalized" else "resting_bpm"]
    return daily_admission.admission_for(book, winner, "selected").value


async def _mvcc_reader(sessions):
    from app.db.dialect import database as dialect

    session = sessions()
    # Not a snapshot-taking statement: the snapshot starts at the first query after it.
    await dialect(session).control(session, text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    return session


async def check_pg_snapshot_fence_mvcc(sessions, change):
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    assert sessions.kw["bind"].dialect.name == "postgresql"
    base, before, after, rotated = _MVCC_VERSIONS
    if change == "choice":
        context, _, _, _ = await _choice_window(sessions, events=_CHOSEN)
        expected = {61: 3600.0, 62: 14400.0, 63: 3600.0, 64: 14400.0}
        assert await _mvcc_write(sessions, change, base)
    else:
        context = selected_build_context()
        expected = {version: version for version in _MVCC_VERSIONS}
        assert await _mvcc_write(sessions, change, base)

    async def prepare():
        await build_range(sessions, DAY, DAY, "UTC", context=context, account_inputs=True)

    log = []
    await prepare()
    async with sessions() as session:
        log.append(("prepared", await _mvcc_answer(session, context, change)))
    # A commit after preparation, before the reader's first snapshot-taking statement.
    reader = await _mvcc_reader(sessions)
    try:
        log.append(("committed", before, await _mvcc_write(sessions, change, before)))
        with pytest.raises(BudgetError, match="inputs_changed_retry"):
            await _mvcc_answer(reader, context, change)
    finally:
        await reader.close()
    await prepare()
    # A commit after the snapshot was acquired: the entire old answer stays coherent.
    reader = await _mvcc_reader(sessions)
    try:
        from app.services.interpretation import daily_replay

        plan = await daily_replay.plan_window(
            reader, (DAY,), "UTC", context=context, sleep_choices=change == "choice"
        )
        assert plan.revisions
        log.append(("committed", after, await _mvcc_write(sessions, change, after)))
        log.append(("old snapshot", await _mvcc_answer(reader, context, change)))
    finally:
        await reader.close()
    await prepare()
    async with sessions() as session:
        log.append(("fresh", await _mvcc_answer(session, context, change)))
    log.append(("committed", rotated, await _mvcc_write(sessions, change, rotated)))
    await prepare()
    async with sessions() as session:
        log.append(("rotated", await _mvcc_answer(session, context, change)))
    assert log == [
        ("prepared", expected[base]),
        ("committed", before, True),
        ("committed", after, True),
        ("old snapshot", expected[before]),
        ("fresh", expected[after]),
        ("committed", rotated, True),
        ("rotated", expected[rotated]),
    ], log


async def _compact_counts_scenario(sessions):
    """§13's count shapes over (D-1, D), UTC: rest 61 and 0 on D (one member), an all
    invalid rest on D-1 (zero members), two valid conflicting HRV values on D (two), steps
    across midnight (a member on both dates) and a night waking on D."""
    hrv = "daily-heart-rate-variability"
    hour = timedelta(hours=1)
    previous = DAY - timedelta(days=1)
    await store(
        sessions,
        REST,
        summary(REST, "r61", DAY, beatsPerMinute=61),
        summary(REST, "r0", DAY, beatsPerMinute=0),
        summary(REST, "bad", previous, beatsPerMinute=-1),
    )
    await store(
        sessions, hrv, summary(hrv, "h31", DAY, rmssd=31), summary(hrv, "h33", DAY, rmssd=33)
    )
    await store(sessions, "steps", steps("midnight", 120, T0 - hour, T0 + hour))
    await store(
        sessions,
        "sleep",
        sleep("night", T0 - 2 * hour, T0 + 6 * hour, summary={"minutesAsleep": 420}),
    )
    return None, (previous, DAY)


COMPACT_CASES = (
    "counts",
    "refused",
    "mismatch",
    "unexpected",
    "direct-apple",
    "direct-garmin-demo",
)


async def _count_read(sessions, context, dates, statements):
    """One count read: the revision projection with scoped accounting, then the single
    item statement with its paid input arm. Returns (counts, items, statements per step)."""
    from app.services.interpretation import daily_replay

    async with sessions() as session:
        before = len(statements)
        cache, counts = await daily_replay.count_window(session, dates, "UTC", context=context)
        planned = len(statements)
        items = cache.items(session, counts=counts)
        found = []
        try:
            async for item in items:
                found.append(
                    (item["date"], item["state"], dict(counts.of(date.fromisoformat(item["date"]))))
                )
        finally:
            await items.aclose()
    return counts, found, (planned - before, len(statements) - planned)


def _book_counts(window):
    """The independent oracle: each Google stream's sealed scientific member count."""
    return {
        day: {
            key: daily_admission.admission_for(book, key, "scientific").observation_count
            for key in book.streams
            if key.provider == "GOOGLE"
        }
        for day, book in window.books.items()
    }


async def check_compact_window_spends_once_and_streams(sessions, monkeypatch, case):
    """The count arm: one item statement whose first arm returns each paid Google input
    once (joined by kind and byte cost, bodies guarded in SQL), whose descriptor arm
    compares the current candidates, and whose last arm is the per-day result. Counts are
    scientific members per stream (diagnostics and links never count), equal to the
    sealed book's, the same cold and warm; a refused occurrence omits its count and
    returns no body; a changed paid row or an unexpected candidate discards the attempt.
    The direct sink counts every admitted direct cell of the dashboard collection."""
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError

    assert callable(getattr(daily_replay, "count_window", None)), (
        "a compact window must count its paid inputs in the item statement"
    )
    if case.startswith("direct-"):
        await _check_direct_count_sink(sessions, case.removeprefix("direct-"))
        return
    scenario = _replay_refused_scenario if case == "refused" else _compact_counts_scenario
    settings, dates = await scenario(sessions)
    context = selected_build_context(settings)
    with pytest.MonkeyPatch.context() as patch:
        if case == "refused":
            from app.services.interpretation import canonical_daily

            patch.setattr(canonical_daily, "MAX_INPUT_RECORDS", REPLAY_ROW_LIMITS["refused"])
        await build_range(
            sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True
        )
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    if case in {"mismatch", "unexpected"}:
        await _lagging_count_drift(sessions, case, dates)
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            with pytest.raises(BudgetError, match="inputs_changed_retry"):
                await _count_read(sessions, context, dates, statements)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        return
    async with sessions() as session:
        plan = await daily_replay.plan_window(session, dates, "UTC", context=context)
        await daily_replay.load_paid(session, plan)
        oracle = _book_counts(await daily_replay.replay_window(session, plan, context=context))
    decodes = _BodyDecodes(monkeypatch, "synthetic/")
    runs = []
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        for _ in ("cold", "warm"):
            statements.clear()
            decodes.calls.clear()
            counts, found, steps_taken = await _count_read(sessions, context, dates, statements)
            runs.append((counts, found, steps_taken, list(statements), len(decodes.calls)))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    google = sorted(
        {i for scope in plan.paid for i in plan.raw_ids(scope[1]) if scope[1].startswith("google.")}
    )
    for counts, found, steps_taken, executed, decoded in runs:
        # One revision projection, one item statement; nothing per day, nothing nested.
        assert steps_taken == (1, 1) and len(executed) == 2
        # Each paid Google input is returned and decoded once, whatever its occurrences.
        assert decoded == len(google)
        assert [state for _, state, _ in found] == ["current"] * len(dates)
        assert {date.fromisoformat(day): value for day, _, value in found} == {
            day: oracle[day] for day in dates
        }
        assert counts.omitted == frozenset(plan.skipped)
    assert runs[0][1] == runs[1][1]
    if case == "counts":
        by_metric = {
            (day, key.metric): count for day in dates for key, count in oracle[day].items()
        }
        previous = dates[0]
        assert by_metric[DAY, "resting_bpm"] == 1 and by_metric[previous, "resting_bpm"] == 0
        assert by_metric[DAY, "hrv_ms"] == 2
        assert by_metric[DAY, "steps"] == by_metric[previous, "steps"] == 1
        assert by_metric[DAY, "sleep_seconds"] == 1
    else:
        # Paid on D-1 and refused on D: one body, a count on D-1 only, D's count omitted.
        [crossing] = plan.raw_ids("google.steps")
        assert plan.occurrences("google.steps", crossing) == (_D0,)
        assert (_D1, "google.steps") in runs[0][0].omitted
        assert not [key for key in runs[0][0].of(_D1) if key.metric == "steps"]


async def _lagging_count_drift(sessions, case, dates):
    """A paid row grows (its byte cost no longer matches the payment) or a new candidate
    arrives; the invalidation lags, so every day still looks current."""
    from derived_records import REGISTRY, store_records

    from app.models.derived import DerivedDay

    async with sessions.begin() as session:
        revisions = dict((await session.execute(select(DerivedDay.day, DerivedDay.revision))).all())
        if case == "mismatch":
            identifier = await session.scalar(
                select(RawHealthData.id).where(
                    RawHealthData.google_data_point_id == summary(REST, "r61")["name"]
                )
            )
            grown = summary(REST, "r61", DAY, beatsPerMinute=61, note="grown")
            await session.execute(
                update(RawHealthData).where(RawHealthData.id == identifier).values(raw_json=grown)
            )
        else:
            await store_records(
                session, REGISTRY[REST], [summary(REST, "late", DAY, beatsPerMinute=62)]
            )
    async with sessions.begin() as session:
        for day, revision in revisions.items():
            await session.execute(
                update(DerivedDay)
                .where(DerivedDay.day == day)
                .values(revision=revision, built_revision=revision)
            )


async def _check_direct_count_sink(sessions, scenario):
    """The daily transfer's live direct capture at the dashboard collection: every direct
    archive read traced into the transfer's builder by the collection's own statements
    (no additional statement), each admitted direct cell (losers included) one aggregate
    observation equal to the cached cards' direct streams. A Google value on the same date
    is not a direct cell."""
    from app.services.dashboard_views import dashboard_data, selected_build_context
    from app.services.dashboard_views.selected_read import provider_code, source_code
    from app.services.interpretation import LiveDirect
    from app.services.interpretation.derived import build_range
    from app.services.readers import AdmissionBuilder, DashboardQuery

    settings, dates = await REPLAY_SCENARIOS[scenario](sessions)
    await store(sessions, REST, summary(REST, "google", DAY, beatsPerMinute=61))
    context = selected_build_context(settings)
    await build_range(sessions, dates[0], dates[-1], "UTC", context=context, account_inputs=True)
    card = await _cached_card(sessions, context, dates)
    expected = {
        (
            date.fromisoformat(item["date"]),
            stream["metric"],
            stream["provider"],
            stream["source"],
        ): len(stream["observations"])
        for item in card
        for stream in item["result"]["streams"]
        if stream["provider"] != "GOOGLE"
    }
    assert expected and set(expected.values()) == {1}
    query = DashboardQuery(dates[-1], len(dates), "UTC")
    engine = sessions.kw["bind"]
    executed = {True: [], False: []}
    live = LiveDirect(AdmissionBuilder())
    for with_sink in (False, True):

        def observe(_conn, _cursor, statement, _params, _context, _many, key=with_sink):
            executed[key].append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            async with sessions() as session:
                await dashboard_data(
                    session, query=query, settings=settings, direct=live if with_sink else None
                )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
    sink: dict = {}
    for name, pairs in live.reads.items():
        assert name != "google", live.reads
        for found, _ in pairs:
            for day, cells in found.days.items():
                for metric, cell in cells.items():
                    source = source_code(cell.source, cell.reported_platform())
                    key = day, metric, provider_code(cell.provider), source
                    sink[key] = sink.get(key, 0) + 1
    assert live.done and sink == expected, (sink, expected)
    assert len(executed[True]) == len(executed[False])


async def _cached_card(sessions, context, dates):
    from app.services.interpretation.derived import daily_cache_read

    async with sessions() as session:
        cache = await daily_cache_read(session, dates[0], dates[-1], "UTC", context=context)
        items = cache.items(session)
        try:
            return [item async for item in items]
        finally:
            await items.aclose()


# Run 4c · the public seams read the sealed window only


class _SignatureReads:
    """Every ``load_inputs`` call of H and V: the explicit IDs each signature read used."""

    def __init__(self, monkeypatch):
        from app.services.interpretation import dashboard_baseline, health_interpretation

        self.calls = []
        original = load_inputs

        async def spied(session, kinds, **kwargs):
            self.calls.append(kwargs.get("raw_ids"))
            return await original(session, kinds, **kwargs)

        for module in (health_interpretation, dashboard_baseline):
            monkeypatch.setattr(module, "load_inputs", spied)


def _observed(sessions):
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    return engine, statements, observe


async def check_replay_replaces_attachment_and_bridge(sessions, monkeypatch):
    """The public warm 14-day streams baseline: one retained body loaded once and decoded
    once across every parser entry point, fourteen 1440 values, no other body statement
    (no per-day attachment, no driver JSON), both signature reads over the same paid IDs,
    and the old bridge and attachment readers are gone. A fresh request repeats it."""
    from app.services.interpretation import (
        canonical_daily,
        interpretation_data,
        interpretation_series,
    )

    last = DAY + timedelta(days=13)
    record = steps("fourteen", 20160, T0, T0 + timedelta(days=14))
    await store(sessions, "steps", record)
    query = dict(start_date=str(DAY), end_date=str(last), metric="steps", basis="streams")
    cold = await call(sessions, "baseline", **query)
    assert len(cold["summaries"]) == 14, cold
    engine, statements, observe = _observed(sessions)
    decodes = _BodyDecodes(monkeypatch, record["name"])
    reads = _SignatureReads(monkeypatch)
    for _ in range(2):
        statements.clear()
        decodes.calls.clear()
        reads.calls.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            warm = await call(sessions, "baseline", **query)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        assert [row["value"] for row in warm["summaries"]] == [1440] * 14
        assert [row["date"] for row in warm["summaries"]] == [
            str(DAY + timedelta(days=n)) for n in range(14)
        ]
        # The closing round's cost stop: every statement of the request, transaction setup
        # included (SQLite 27, the design's number; PostgreSQL 29, its own unchanged base).
        expected = 27 if engine.dialect.name == "sqlite" else 29
        assert len(statements) == expected, "\n----\n".join(statements)
        # One retained body, decoded once with its wire types; no other body statement.
        bodies = _returned_bodies(statements)
        assert len(bodies) == 1, "\n----\n".join(bodies)
        assert decodes.calls == [{"retain_wire_types": True}]
        assert not [s for s in statements if "step_json" in s or "sleep_json" in s]
        assert not [s for s in statements if "summary_json" in s]
        # Both signature reads name the same paid IDs; the second verifies.
        first, second = reads.calls
        assert isinstance(first, PaidLoad) and isinstance(second, PaidLoad)
        assert first.plan is second.plan and (first.verify, second.verify) == (False, True)
        assert len(first.plan.paid_raw_ids()) == 1
    # The bridge and the attachment readers are gone, not merely unused.
    for module, names in (
        (interpretation_series, ("attach_admission", "_selected_step_trace", "admitted_streams")),
        (interpretation_series, ("RawMethodRows", "definition_groups", "_witness_groups")),
        (interpretation_series, ("_source_members", "_matches_google_definition")),
        (canonical_daily, ("daily_admission", "_project_internal_groups")),
        (interpretation_data, ("AdmittedDay", "legacy_admission", "DailyMember")),
        (interpretation_data, ("DailyAdmission",)),
    ):
        for name in names:
            assert not hasattr(module, name), f"{module.__name__}.{name} still exists"


def _returned_bodies(statements):
    """Statements that return retained text: ``body_statements`` without the verifying
    comparison (one boolean per paid ID) and the signature read's count and length
    aggregate, which return no body."""
    return [
        statement
        for statement in body_statements(statements)
        if "verified_inputs" not in statement
        and not statement.startswith("SELECT count(*) AS count_1, sum(length(")
    ]


def _drop_book(day, *, stream=False):
    """The new handoff after a successful replay, before any consumer: the same window
    with one promised day's book (or one of its streams) removed."""
    from dataclasses import replace

    from app.services.interpretation import interpretation_series

    original = interpretation_series.replay_window

    async def dropped(session, plan, *, context):
        window = await original(session, plan, context=context)
        books = dict(window.books)
        if stream:
            book = books[day]
            [key] = [key for key in book.streams if key.metric == "steps"]
            streams = {k: v for k, v in book.streams.items() if k != key}
            books[day] = replace(book, streams=streams)
        else:
            del books[day]
        return replace(window, books=books)

    return dropped


async def check_no_wire_fallback_for_any_basis(sessions, monkeypatch):
    """A window whose promised book (or promised stream) is missing after a successful
    replay refuses the whole derived read on every basis: no summaries, no selected
    attachment, no cursor. The cached card still holds a plausible 65 with a valid count,
    digest, first 64 IDs and ``complete=False``; none of it is reachable. An intact
    window answers, and a fresh request after the injection is undone answers again."""
    from app.services.interpretation import dashboard_baseline, interpretation_series

    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(65)),
        steps("rejected", -1, T0 + timedelta(hours=3), T0 + timedelta(hours=4)),
    )
    bases = ({}, {"basis": "streams"}, {"basis": "selected"})
    for args in bases:
        intact = await call(sessions, "baseline", metric="steps", **args)
        assert [row["value"] for row in intact["summaries"]] == [65], (args, intact)
    for stream in (False, True):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(interpretation_series, "replay_window", _drop_book(DAY, stream=stream))
            for args in bases:
                for action in ("baseline", "analyze"):
                    refused = await call(sessions, action, metric="steps", **args)
                    assert refused["code"] == "inputs_changed_retry", (args, refused)
                    assert "summaries" not in refused and "next_cursor" not in refused
                    assert "selected_interpretation" not in refused
            from app.services.dashboard_views import selected_build_context

            async with sessions() as session:
                answer = await dashboard_baseline.dashboard_baseline(
                    session, DAY, "UTC", context=selected_build_context()
                )
            assert (answer["state"], answer["refusal"], answer["rows"]) == (
                "refused",
                "inputs_changed_retry",
                [],
            )
    for args in bases:
        again = await call(sessions, "baseline", metric="steps", **args)
        assert [row["value"] for row in again["summaries"]] == [65]


# S6.07 extended: every remaining daily consumer, and every promised slice of a book.
NO_FALLBACK_CONSUMERS = (
    "baseline",
    "relationship",
    "sleep",
    "selected-sleep",
    "default-qualification",
    "displayed",
    "compact",
    "legacy",
)
_SLICES = ("book", "stream", "selected", "partition")


def _drop_slice(day, part, metric, target="replay_window"):
    """The handoff after a successful replay, before any consumer: the same window with
    one promised part of a day's book removed. ``book``: the whole day; ``stream``: the
    metric's Google stream; ``selected``: the metric's sealed winner, its links and its
    selected slices; ``partition``: the metric's Google scientific method slices."""
    from dataclasses import replace

    from app.services.interpretation import interpretation_series

    original = getattr(interpretation_series, target)

    async def dropped(session, plan, **kwargs):
        window = await original(session, plan, **kwargs)
        books = dict(window.books)
        book = books[day]
        if part == "book":
            del books[day]
            return replace(window, books=books)
        google = [k for k in book.streams if k.metric == metric and k.provider == "GOOGLE"]
        if part == "stream":
            assert google, (metric, list(book.streams))
            streams = {k: v for k, v in book.streams.items() if k not in google}
            books[day] = replace(book, streams=streams)
        elif part == "selected":
            winner = book.winners[day, metric]
            books[day] = replace(
                book,
                winners={k: v for k, v in book.winners.items() if k != (day, metric)},
                cells={k: v for k, v in book.cells.items() if k != winner},
                reductions={k: v for k, v in book.reductions.items() if k[0] != winner},
            )
        else:
            slices = [k for k in book.reductions if k[0] in google and k[1] == "scientific"]
            assert slices, (metric, list(book.reductions))
            books[day] = replace(
                book, reductions={k: v for k, v in book.reductions.items() if k not in slices}
            )
        return replace(window, books=books)

    return dropped


async def _no_fallback_fixture(sessions):
    """65 adjacent valid one-minute 1s and a rejected −1 (steps), and one FITBIT night
    of 7200 s waking on D (sleep)."""
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(65)),
        steps("rejected", -1, T0 + timedelta(hours=3), T0 + timedelta(hours=4)),
    )
    await store(sessions, "sleep", sleep("night", T0 + timedelta(hours=4), T0 + timedelta(hours=6)))


def _refused(answer, args):
    assert answer.get("code") == "inputs_changed_retry", (args, answer)
    for name in ("summaries", "next_cursor", "selected_interpretation", "candidates"):
        assert name not in answer, (args, name, answer)


async def _displayed_claim(sessions, metric):
    """The dashboard's own displayed source of ``metric`` on D, as the board shows it."""
    from app.services.dashboard_views import selected_build_context
    from app.services.dashboard_views.dashboard import DashboardQuery, dashboard_data
    from app.services.interpretation import dashboard_baseline

    context = selected_build_context()
    await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", context=context)
    async with sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), include_selected_sources=True
        )
    [row] = board["days"]
    shown = row["sources"][metric]["selected"]
    return context, dashboard_baseline.DisplayedSelection(
        board["selection_key"], {metric: dashboard_baseline.DisplayedSource.model_validate(shown)}
    )


async def _consumer_reads(sessions, consumer, *, intact, metric=None):
    """Run one consumer's public reads; ``intact``: assert its answer, else its refusal."""
    from app.services.interpretation import dashboard_baseline

    if consumer in {"baseline", "relationship", "sleep", "selected-sleep"}:
        bases = ({}, {"basis": "streams"}, {"basis": "selected"})
        reads = {
            "baseline": [("baseline", {"metric": "steps", **b}) for b in bases]
            + [("analyze", {"metric": "steps", **b}) for b in bases],
            "relationship": [
                ("relationship", {"metric": "steps", "other_metric": "sleep_seconds", **b})
                for b in bases
            ],
            "sleep": [("sleep", {})],
            "selected-sleep": [("sleep", {"basis": "selected"})],
        }[consumer]
        for action, args in reads:
            answer = await call(sessions, action, **args)
            if not intact:
                _refused(answer, (action, args))
            elif action in {"baseline", "analyze"}:
                assert [row["value"] for row in answer["summaries"]] == [65], (args, answer)
            elif action == "sleep":
                values = [row.get("value", row.get("total_seconds")) for row in answer["summaries"]]
                assert 7200 in values, (args, answer)
            else:
                assert "code" not in answer, (args, answer)
        return
    if consumer == "default-qualification":
        # The default read qualifies the selected cells before its final verification and
        # attaches them only from a complete window.
        answer = await call(sessions, "baseline", metric="steps")
        if intact:
            [cell] = answer["selected_interpretation"]["cells"]
            assert (cell["metric"], cell["value"]) == ("steps", 65), answer
        else:
            _refused(answer, "default")
        return
    if consumer == "displayed":
        for shown_metric in (metric,) if metric else ("steps", "sleep_seconds"):
            context, claim = await _displayed_claim(sessions, shown_metric)
            for shown in (claim, replace_key(claim)):
                positions: dict = {}
                async with sessions() as session:
                    answer = await dashboard_baseline.dashboard_baseline(
                        session, DAY, "UTC", context=context, displayed=shown, row_indices=positions
                    )
                if intact:
                    assert answer["state"] == "ready", answer
                    if shown is claim:
                        row = answer["rows"][positions[shown_metric]]
                        expected = {"steps": 65, "sleep_seconds": 7200}[shown_metric]
                        assert row["value"] == expected, answer
                    else:
                        # A changed claim is not comparable, but still read from a
                        # complete window.
                        changed = {shown_metric: "displayed_selection_changed"}
                        assert answer["not_comparable"] == changed, answer
                else:
                    assert (answer["state"], answer["refusal"], answer["rows"]) == (
                        "refused",
                        "inputs_changed_retry",
                        [],
                    ), (shown_metric, shown is claim, answer)
                    assert positions == {}
        return
    if consumer == "legacy":
        # A caller without selected context: the legacy days with the current Google plan,
        # replayed by the scientific producer alone (H's default read and V's plain read).
        from app.services.interpretation.archive_query import ArchiveQuery
        from app.services.interpretation.health_interpretation import interpret

        query = ArchiveQuery.model_validate({"action": "baseline", "metric": "steps", **QUERY_D})
        # The standalone legacy build contract runs outside the read snapshot.
        await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", account_inputs=False)
        async with sessions() as session:
            answer = await interpret(session, query)
        async with sessions() as session:
            plain = await dashboard_baseline.dashboard_baseline(session, DAY, "UTC")
        if intact:
            assert [row["value"] for row in answer["summaries"]] == [65], answer
            assert plain["state"] == "ready", plain
        else:
            _refused(answer, "legacy")
            assert (plain["state"], plain["refusal"], plain["rows"]) == (
                "refused",
                "inputs_changed_retry",
                [],
            ), plain
        return
    raise AssertionError(consumer)


QUERY_D = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}


def replace_key(claim):
    """The same displayed claim under another dashboard key."""
    from dataclasses import replace

    return replace(claim, key="0" * 64)


async def _compact_daily(sessions, *, intact):
    """The compact daily read: an intact count arm counts members; a promised count the
    arm did not produce discards the attempt (one fresh retry), and the day is then
    delivered stale with no count, never an invented one."""
    from app.services.umay.codex_health import read_health

    query = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    reply = await read_health(sessions, query)
    [card] = reply["derived"]["days"]
    if intact:
        assert card["state"] == "current", card
        counts = {row["metric"]: row.get("observation_count") for row in card["result"]["streams"]}
        assert reply["derived"]["detail"] == "summary"
        assert counts == {"steps": 65, "sleep_seconds": 91}, counts
        return
    assert card["state"] == "stale", card
    assert card.get("result") is None and card["reason_codes"] == ["inputs_changed_retry"]
    assert "observation_count" not in dumps(card)


async def check_no_wire_fallback_downstream(sessions, monkeypatch, consumer):
    """S6.07 for every remaining daily consumer: a window missing any promised part of a
    day's book (the whole book, a Google stream, the sealed selected winner, or a
    scientific method slice) refuses the consumer's read; nothing of the cached card is
    reachable. The compact read's equivalent is a promised count the arm did not produce.
    An intact window answers, and a fresh request after the injection answers again."""
    from app.services.interpretation import daily_replay, interpretation_series

    await _no_fallback_fixture(sessions)
    if consumer == "compact":
        # Ninety more one-minute sessions force the summary detail (counted rows).
        night = T0 + timedelta(hours=7)
        minute = timedelta(minutes=1)
        await store(
            sessions,
            "sleep",
            *(
                sleep(f"nap-{i:02}", night + i * minute, night + (i + 1) * minute)
                for i in range(90)
            ),
        )
        await _compact_daily(sessions, intact=True)
        of = daily_replay.WindowCounts.of
        for part in ("day", "stream"):

            def produced(counts, day, part=part):
                # The count arm's vector for D, missing the day or one stream.
                found = dict(of(counts, day))
                if day == DAY and part == "day":
                    return {}
                if day == DAY:
                    [key] = [k for k in found if k.metric == "steps"]
                    del found[key]
                return found

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(daily_replay.WindowCounts, "of", produced)
                await _compact_daily(sessions, intact=False)
        await _compact_daily(sessions, intact=True)
        return
    target = "replay_current" if consumer == "legacy" else "replay_window"
    await _consumer_reads(sessions, consumer, intact=True)
    metrics = ("sleep_seconds",) if consumer in {"sleep", "selected-sleep"} else ("steps",)
    if consumer in {"relationship", "displayed"}:
        metrics = ("steps", "sleep_seconds")
    failures = []
    for metric in metrics:
        for part in _SLICES:
            if consumer == "legacy" and part == "selected":
                continue  # no selected value without selected context
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(interpretation_series, target, _drop_slice(DAY, part, metric, target))
                try:
                    await _consumer_reads(sessions, consumer, intact=False, metric=metric)
                except AssertionError as exc:
                    failures.append(f"{consumer} {metric} {part}: {str(exc)[:300]}")
    assert not failures, "\n".join(failures)
    await _consumer_reads(sessions, consumer, intact=True)


async def check_admission_is_storage_and_proof_neutral(sessions, case):
    """S6.06: the full sealed-replay path is storage, proof and response neutral against
    the fixed parent assembly (literal facts in ``support.daily_neutrality_parent``).

    Every case builds both methods cold, records the stored cache rows, ledger, package
    day proofs and package check bytes (with and without derived rows), runs every
    daily-derived consumer (default, streams, selected, analyze, relationship, both
    sleep actions, the compact daily read, a paged read, the dashboard view and its
    baseline with and without displayed sources), records storage again, rebuilds warm
    (no build) and repeats the reads. Each read must enter the paid replay and its
    verifying pass, and each compact daily read the sealed count arm."""
    from app.services.interpretation import interpretation_series
    from support.daily_neutrality import (
        CASES,
        SUMMARY_COUNTS,
        canonical,
        flatten,
        observe_case,
    )
    from support.daily_neutrality_parent import AUTHORIZED_DELTAS, POSTGRESQL, SQLITE

    async with sessions() as session:
        engine = session.bind.dialect.name
    expected = {
        key: value
        for key, value in (SQLITE if engine == "sqlite" else POSTGRESQL).items()
        if key.split("/", 1)[0] == case
    }
    entered: dict[str, int] = {"replay": 0, "verify": 0, "count": 0}

    def counted(name, function):
        async def call_through(*args, **kwargs):
            entered[name] += 1
            return await function(*args, **kwargs)

        return call_through

    with pytest.MonkeyPatch.context() as patch:
        for name, attribute in (("replay", "replay_window"), ("verify", "verify_window")):
            original = getattr(interpretation_series, attribute)
            patch.setattr(interpretation_series, attribute, counted(name, original))
        from app.services.interpretation import daily_transfer

        ready = daily_transfer.DailyTransfer.ready

        async def readied(counts, day):
            # A real compact count pass: the arm rows before this day were consumed.
            entered["count"] += 1
            await ready(counts, day)

        patch.setattr(daily_transfer.DailyTransfer, "ready", readied)
        observed = await observe_case(sessions, case)
    found = {
        key: value
        for version, facts in observed.items()
        for key, value in flatten(case, version, facts).items()
    }
    assert set(CASES) >= {case} and expected, case
    for key, (parent, current, _attribution) in AUTHORIZED_DELTAS.items():
        if key in expected:
            assert expected[key] == parent, key
            expected[key] = current
    # The complete summary count vector of every summary-detail daily reply, by date,
    # stream identity and position, before any normalization.
    for (name, version), vector in SUMMARY_COUNTS.items():
        if name == case:
            expected[f"{case}/{version}/daily-counts"] = canonical(vector)
    differing = sorted(
        key for key in found.keys() | expected.keys() if found.get(key) != expected.get(key)
    )
    assert not differing, [(key, expected.get(key), found.get(key)) for key in differing]
    for version in observed:
        prefix = f"{case}/{version}/package/"
        shared = {
            key[len(prefix) :]: value for key, value in found.items() if key.startswith(prefix)
        }
        assert {key[5:]: v for key, v in shared.items() if key.startswith("True/")} == {
            key[6:]: v for key, v in shared.items() if key.startswith("False/")
        }
    # Every version ran each selected-context read twice through the paid replay and its
    # verifying pass.
    assert entered["replay"] >= 2 * len(observed) and entered["verify"] >= 2 * len(observed)
    # ... and each compact daily read through the sealed count arm.
    assert entered["count"] >= 2 * len(observed), entered


async def _direct_garmin_normalized(sessions):
    from app.core.providers import GARMIN, garmin_record_key
    from app.models.health import RestingHeartRate

    async with sessions.begin() as session:
        session.add_all(
            [
                RestingHeartRate(
                    provider=GARMIN,
                    google_data_point_id=garmin_record_key("resting-heart-rate", str(DAY), "v2"),
                    source_record_id=f"resting-heart-rate:{DAY}",
                    timestamp=T0,
                    bpm=61,
                ),
                SleepSession(
                    provider=GARMIN,
                    google_data_point_id=garmin_record_key("sleep", str(DAY)),
                    source_record_id=f"sleep:{DAY}",
                    start_time=T0 - timedelta(hours=2),
                    end_time=T0 + timedelta(hours=6),
                    duration_seconds=Decimal(28800),
                    deep_sleep_seconds=Decimal(3600),
                    light_sleep_seconds=Decimal(20000),
                    rem_sleep_seconds=Decimal(5200),
                    awake_seconds=Decimal(0),
                ),
                Steps(
                    provider=GARMIN,
                    google_data_point_id=garmin_record_key("steps", str(DAY)),
                    source_record_id=f"steps:{DAY}",
                    start_time=T0,
                    end_time=T0 + timedelta(days=1),
                    count=Decimal(7000),
                ),
            ]
        )


async def _direct_garmin_raw(sessions):
    from garmin_records import daily_summary, store_page
    from garmin_records import sleep as garmin_sleep

    from app.services.providers.garmin_normalize import normalize_window

    now = T0 + timedelta(days=1, hours=2)
    await store_page(sessions, "daily-summaries", [daily_summary(DAY)], now)
    await store_page(sessions, "sleep", [garmin_sleep(DAY)], now)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)


async def _direct_apple(sessions):
    from apple_norm_records import quantity
    from apple_norm_records import sleep as apple_sleep
    from test_apple_readers import ingest

    await ingest(
        sessions,
        quantity("RestingHeartRate", 58, "count/min", T0 + timedelta(hours=8)),
        quantity("StepCount", 900, "count", T0 + timedelta(hours=9), T0 + timedelta(hours=10)),
        apple_sleep("AsleepCore", T0 + timedelta(hours=1), T0 + timedelta(hours=4)),
    )


async def _direct_demo(sessions):
    from zoneinfo import ZoneInfo

    from app.services.providers.demo_archive import load_sample

    async with sessions.begin() as session:
        await load_sample(session, ZoneInfo("UTC"), T0 + timedelta(days=1, hours=12))


DIRECT_WITHOUT_CELL = {
    "garmin-normalized": (_direct_garmin_normalized, set()),
    "garmin-raw": (_direct_garmin_raw, set()),
    "apple": (_direct_apple, set()),
    "demo": (_direct_demo, set()),
}


async def check_direct_stream_without_sealed_cell(sessions, fixture):
    """No cached direct stream reaches the book without a sealed aggregate cell of its
    provider and metric, the sample data's legacy sleep included (its adapter seals the
    exact binary fraction of its legacy result). With the cells removed from an otherwise
    intact window, the same read refuses instead of answering from the cached stream."""
    from dataclasses import replace

    from app.services.interpretation import daily_publication, interpretation_series
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings

    seed, expected = DIRECT_WITHOUT_CELL[fixture]
    await seed(sessions)
    settings = apple_settings()
    reached: set[tuple[str, str]] = set()
    proven: set[tuple[str, str]] = set()
    # The common ownership check of the publication gate (every direct stream).
    original = daily_publication._owning_cell

    def observed(group, book):
        stream = group.get("provider"), group["metric"]
        cells = {
            (key.provider, key.metric)
            for (key, basis, _), _ in book.reductions.items()
            if basis == "projected"
        }
        (proven if stream in cells else reached).add(stream)
        return original(group, book)

    query = {"action": "baseline", "basis": "streams", "start_date": str(DAY)}
    query |= {"end_date": str(DAY), "timezone": "UTC"}
    if fixture == "demo":
        # The sample data's whole streams page exceeds the response budget: its night.
        query["metric"] = "sleep_seconds"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_publication, "_owning_cell", observed)
        intact = await read_health(sessions, query, settings=settings)
    assert reached == expected, (fixture, reached, proven)
    providers = {provider for provider, _ in proven} - {"GOOGLE"}
    assert providers, (fixture, intact)
    assert "summaries" in intact, intact

    def without_cells(replay):
        async def dropped(*args, **kwargs):
            window = await replay(*args, **kwargs)
            books = {
                day: replace(
                    book,
                    reductions={
                        key: value
                        for key, value in book.reductions.items()
                        if key[1] != "projected" or key[0].provider == "GOOGLE"
                    },
                )
                for day, book in window.books.items()
            }
            return replace(window, books=books)

        return dropped

    with pytest.MonkeyPatch.context() as patch:
        replay = interpretation_series.replay_window
        patch.setattr(interpretation_series, "replay_window", without_cells(replay))
        refused = await read_health(sessions, query, settings=settings)
    assert refused.get("code") == "inputs_changed_retry", (fixture, refused)
    assert "summaries" not in refused


async def _apple_edge_chain(sessions, zone, day):
    """One Apple stage group on a staged midnight-rollback date that crosses the build's
    initial reach (one day before the window): the initial read sees it start within an
    hour of that edge, so the real build widens and finds three earlier fragments.
    30-minute core fragments every 85 minutes, waking at 06:00 local time."""
    from apple_norm_records import sleep as apple_sleep
    from test_apple_readers import ingest

    local = ZoneInfo(zone)
    start = datetime.combine(day, time.min, local).astimezone(UTC)
    wake = datetime.combine(day, time(6), local).astimezone(UTC)
    first = start - timedelta(days=1) - timedelta(minutes=235)
    fragments = []
    left = first
    while left + timedelta(minutes=30) <= wake:
        fragments.append(apple_sleep("AsleepCore", left, left + timedelta(minutes=30)))
        left += timedelta(minutes=85)
    await ingest(sessions, *fragments)
    return len(fragments)


APPLE_EDGE_CASES = ("ordinary", "staged")


async def check_staged_apple_sleep_widens_as_the_build(sessions, case):
    """S2.05: an Apple group that needs the real build's guarded edge expansion. On a
    staged exceptional date (``staged``) its widened fragments are admitted during
    preparation; on an ordinary one-day window the replay's candidate check compares
    what the build widened to. Either replay answers exactly the build's projection: no
    false refusal, no truncated group, no second widening scan in the replay."""
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay
    from app.services.interpretation.derived import build_range, daily_cache_read
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings

    zone, day = (SPLIT_ZONE, SPLIT_DAY) if case == "staged" else ("UTC", DAY)
    fragments = await _apple_edge_chain(sessions, zone, day)
    settings = apple_settings()
    context = selected_build_context(settings)
    await build_range(sessions, day, day, zone, context=context, account_inputs=True)
    async with sessions() as session:
        cache = await daily_cache_read(session, day, day, zone, context=context)
        items = cache.items(session, account_inputs=True)
        [item] = [found async for found in items]
        projected = await context.project_sleep(
            session, item, zone, DailyInputBudget(10_000, 10_000_000)
        )
    expected = projected["result"]["sleep"]
    assert projected["result"]["selected"]["sleep_seconds"]["selected"]["provider"] == "APPLE"
    # The build's projection widened: its one session holds every fragment.
    [listed] = expected["sessions"]
    assert expected["total_seconds"] == fragments * 1800, expected
    async with sessions() as session:
        plan = await daily_replay.plan_window(
            session, (day,), zone, context=context, sleep_choices=True
        )
        assert (day, "apple.sleep_seconds") in plan.paid, plan.skipped
        await daily_replay.load_paid(session, plan)
        window = await daily_replay.replay_window(session, plan, context=context)
        await daily_replay.verify_window(session, plan, context=context)
    replayed = window.sleep[day]
    assert replayed.provider == "APPLE" and replayed.state == "listed"
    assert dict(replayed.sessions) == {listed["key"]: listed["value"]}
    query = {"action": "sleep", "basis": "selected", "start_date": str(day)}
    query |= {"end_date": str(day), "timezone": zone}
    [answer] = (await read_health(sessions, query, settings=settings))["summaries"]
    assert (answer["state"], answer["total_seconds"]) == ("listed", fragments * 1800), answer


_LINKED = tuple(
    {"platform": "FITBIT", "recordingMethod": "DERIVED", "device": {"displayName": name}}
    for name in ("Synthetic A", "Synthetic B")
)


async def _link_devices(sessions, kind, sources=_LINKED):
    from app.models.identity_tables import RawSourceDevice

    async with sessions.begin() as session:
        for source in sources:
            session.add(
                RawSourceDevice(
                    data_type=kind, fingerprint=payload_hash(source), device="d" * 64, decided_at=T0
                )
            )


async def _forge_cached(sessions, change):
    """Rewrite every cached Google stream of the day in place (no revision change): the
    card is only a claim, so a consumer must notice."""
    from app.models.derived import DerivedDay

    async with sessions.begin() as session:
        for row in (await session.scalars(select(DerivedDay))).all():
            result = loads(dumps(row.result))
            for group in result["streams"]:
                if group.get("provider", "GOOGLE") == "GOOGLE":
                    change(group)
            row.result = result


COLLISION_CASES = (
    "linked-zero",
    "linked-zero-reversed",
    "linked-62",
    "conflict-zero",
    "conflict-62",
    "filler",
    "unknown-source",
    "repeated-proof",
    "forged-value",
    "forged-span",
    "outward-span",
)
# scenario -> (resting values per linked source, expected (value, same-device blocker),
# contributing records); a tuple of values is one source's internally conflicting stream.
COLLISION_SCENARIOS = {
    "linked-zero": ((61, 0), (61, False), ("a",)),
    "linked-zero-reversed": ((0, 61), (61, False), ("b",)),
    "linked-62": ((61, 62), (None, True), ("a", "b")),
    "conflict-zero": (((61, 63), 0), (None, False), ("a", "a-2")),
    "conflict-62": (((61, 63), 62), (None, True), ("a", "a-2", "b")),
}


async def check_device_collision_and_span_votes_require_members(sessions, scenario):
    """S1.10: a collision vote is a stream's member presence (even when its own conflict
    nulls its value), never a non-null value or an observation; the evidence digest is the
    contributing origins only; the cached streams are claims that must equal the sealed
    replay's own output. Interval coverage comes from the sealed members' spans, so a
    rejected 1 us filler leaves its microsecond uncovered and a forged span is refused."""
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings("google")
    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}

    async def baseline(metric, **args):
        return await read_health(
            sessions, query | {"action": "baseline", "metric": metric, **args}, settings=settings
        )

    if scenario in COLLISION_SCENARIOS:
        await _check_collision(sessions, scenario, baseline, settings)
    elif scenario == "outward-span":
        await _check_spans_from_slices(sessions, baseline)
    elif scenario.startswith("forged-"):
        await _check_forged_claim(sessions, scenario, baseline)
    else:
        await _check_member_reasons(sessions, scenario, baseline)


def _keyed_digest(digest):
    from support.daily_validity_sleep import apple_settings
    from support.selection_oracle import KeyedOracle

    return KeyedOracle(apple_settings("google")).digest(digest)


async def _check_collision(sessions, scenario, baseline, settings):
    from app.core.plugin_evidence_codec import evidence_for
    from support.selection_oracle import KeyedOracle

    kind = "daily-resting-heart-rate"
    values, (value, collided), contributing = COLLISION_SCENARIOS[scenario]
    records = []
    for name, source, found in zip(("a", "b"), _LINKED, values, strict=True):
        for index, item in enumerate(found if isinstance(found, tuple) else (found,)):
            label = name if index == 0 else f"{name}-{index + 1}"
            records.append(summary(kind, label, source=source, beatsPerMinute=item))
    await store(sessions, kind, *records)
    await _link_devices(sessions, kind)
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    witness = {
        row.google_data_point_id.rsplit("/", 1)[1]: raw_reference(
            "google", row.id, row.payload_hash
        )
        for row in rows
    }
    expected = KeyedOracle(settings).digest(
        evidence_for([witness[name] for name in contributing]).digest
    )
    for args in ({}, {"basis": "streams"}):
        [row] = (await baseline("resting_bpm", **args))["summaries"]
        assert row["value"] == value, (args, row)
        assert ("same_device_multiple_streams" in row["reason_codes"]) is collided, row
        # The diagnostic (or the conflicting) evidence is appended once, in order.
        assert len(row["evidence"]) == len(records), row["evidence"]
        if args:
            assert row["evidence_digest"] == expected, (scenario, contributing)


async def _check_member_reasons(sessions, scenario, baseline):
    kind = "daily-resting-heart-rate"
    if scenario == "repeated-proof":
        # Two contributing fields of one record: two members, one proof link.
        from app.core.plugin_evidence_codec import evidence_for

        hrv = "daily-heart-rate-variability"
        primary = "rootMeanSquareOfSuccessiveDifferencesMilliseconds"
        await store(sessions, hrv, summary(hrv, **{primary: 31, "rmssd": 31}))
        async with sessions() as session:
            [raw] = (await session.scalars(select(RawHealthData))).all()
        witness = raw_reference("google", raw.id, raw.payload_hash)
        for args in ({}, {"basis": "streams"}):
            [row] = (await baseline("hrv_ms", **args))["summaries"]
            assert row["value"] == 31 and len(row["evidence"]) == 2, row
            if args:
                expected = evidence_for([witness]).digest
                assert row["evidence_digest"] == _keyed_digest(expected), row
        return
    if scenario == "unknown-source":
        bare = {"date": str(DAY), "beatsPerMinute": 58}
        await store(
            sessions, kind, {"name": f"synthetic/{kind}/bare", "dailyRestingHeartRate": bare}
        )
        for args in ({}, {"basis": "streams"}):
            [row] = (await baseline("resting_bpm", **args))["summaries"]
            assert row["value"] == 58 and "source_unknown" in row["reason_codes"], row
        return
    gap = T0 + timedelta(hours=12)
    await store(
        sessions,
        "steps",
        steps("morning", 100, T0, gap),
        steps("rejected", -1, gap, gap + timedelta(microseconds=1)),
        steps("evening", 100, gap + timedelta(microseconds=1), T0 + timedelta(days=1)),
    )
    for args in ({}, {"basis": "streams"}):
        [row] = (await baseline("steps", **args))["summaries"]
        assert row["value"] == 200
        assert "incomplete_interval_coverage" in row["reason_codes"], row


async def _check_forged_claim(sessions, scenario, baseline):
    """The cached card disagrees with the sealed replay: never published, refused."""
    kind = "daily-resting-heart-rate"
    hour = timedelta(hours=1)
    await store(sessions, kind, summary(kind, "a", beatsPerMinute=61))
    await store(sessions, "steps", steps("walk", 100, T0, T0 + 12 * hour))
    for args in ({}, {"basis": "streams"}):
        assert [r["value"] for r in (await baseline("resting_bpm", **args))["summaries"]] == [61]

    def forge(group):
        if scenario == "forged-value" and group["metric"] == "resting_bpm":
            group["value"] = 99
        if scenario == "forged-span" and group["metric"] == "steps":
            group["uncertainties"] = []
            for observation in group["observations"]:
                observation["end"] = (T0 + 24 * hour).isoformat()

    await _forge_cached(sessions, forge)
    metric = "resting_bpm" if scenario == "forged-value" else "steps"
    for args in ({}, {"basis": "streams"}):
        refused = await baseline(metric, **args)
        assert refused.get("code") == "inputs_changed_retry", (scenario, args, refused)
        assert "summaries" not in refused


async def _check_spans_from_slices(sessions, baseline):
    """Coverage is recomputed from the sealed slices, never read from a stream's spelled
    spans: the replay's own outward spelling and the cached card both claim a whole-day
    span for a twelve-hour walk (so the claim check passes), yet every basis reports the
    sealed members' twelve hours as incomplete coverage."""
    from dataclasses import replace
    from types import MappingProxyType

    from app.services.interpretation import interpretation_series

    hour = timedelta(hours=1)
    await store(sessions, "steps", steps("walk", 100, T0, T0 + 12 * hour))
    bases = ({}, {"basis": "streams"}, {"basis": "selected"})
    for args in bases:
        [row] = (await baseline("steps", **args))["summaries"]
        assert "incomplete_interval_coverage" in row["reason_codes"], (args, row)

    def stretch(group):
        if group["metric"] == "steps":
            for observation in group["observations"]:
                observation["end"] = (T0 + 24 * hour).isoformat()

    await _forge_cached(sessions, stretch)
    original = interpretation_series.replay_window

    async def spelled(session, plan, **kwargs):
        window = await original(session, plan, **kwargs)
        outward = {}
        for day, groups in window.outward.items():
            copied = {key: loads(dumps(group)) for key, group in groups.items()}
            for group in copied.values():
                stretch(group)
            outward[day] = MappingProxyType(copied)
        return replace(window, outward=MappingProxyType(outward))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(interpretation_series, "replay_window", spelled)
        for args in bases:
            answer = await baseline("steps", **args)
            [row] = answer["summaries"]
            assert row["value"] == 100, (args, row)
            assert "incomplete_interval_coverage" in row["reason_codes"], (args, row)


COMPACT_COUNT_CASES = ("members", "refused")


async def check_compact_counts_members_not_diagnostics_or_links(sessions, case="members"):
    """S1.15: the compact daily read's summary rows count members, never observations,
    diagnostics or proof links. Ninety sleep sessions force the summary detail. A rest
    stream of 61 with a rejected 0 counts 1, an all-invalid oxygen stream 0, two valid
    conflicting HRV values 2, sleep by wake date (ninety nights and one from D-1, never
    the one waking on D+1) 91, an Apple step aggregate over 65 samples 1, the losing
    Apple rest stream 1, and the manual profile its own entries. The same request again
    (warm) delivers byte-identical replies. ``refused``: the window refuses the Apple
    step scope (its rows exceed the room left), so its row has no count and every other
    row keeps its own; the day stays current. Under another evidence key (the keyed
    transfer) the counts are the same and the transfer receipt is identical: the vector
    is matched by full stream identity before the witness keys any group."""
    from apple_norm_records import quantity
    from derived_records import manual
    from test_apple_readers import ingest

    from app.services.interpretation import daily_replay
    from app.services.umay.codex_health import read_health
    from app.services.umay.health_transfer import describe_result
    from support.daily_validity_sleep import apple_settings
    from support.selection_recipient import keyed_settings

    hrv, oxygen = "daily-heart-rate-variability", "daily-oxygen-saturation"
    await store(
        sessions,
        REST,
        summary(REST, "valid", beatsPerMinute=61),
        summary(REST, "zero", beatsPerMinute=0),
    )
    await store(sessions, oxygen, summary(oxygen, "invalid", averagePercentage=-1))
    await store(sessions, hrv, summary(hrv, "h1", rmssd=30), summary(hrv, "h2", rmssd=31))
    midnight = T0 + timedelta(days=1)
    await store(
        sessions,
        "sleep",
        *(
            sleep(f"night-{i:02}", T0 + timedelta(minutes=i), T0 + timedelta(minutes=i + 1))
            for i in range(90)
        ),
        # Both boundaries: a night from D-1 waking on D counts on D; one waking on D+1 not.
        sleep("before", T0 - timedelta(minutes=30), T0 + timedelta(minutes=30)),
        sleep("after", midnight - timedelta(minutes=30), midnight + timedelta(minutes=30)),
    )
    minute = timedelta(minutes=1)
    await ingest(
        sessions,
        quantity("RestingHeartRate", 58, "count/min", T0 + timedelta(hours=8)),
        *(
            quantity("StepCount", 1, "count", T0 + 10 * timedelta(hours=1) + i * minute)
            for i in range(65)
        ),
    )
    await manual(sessions, Decimal("70.5"))
    settings = apple_settings()
    query = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    with pytest.MonkeyPatch.context() as patch:
        if case == "refused":
            # Room for the small scopes (7 rows) and the 91 sleep rows, admitted first by
            # their smaller byte union; not for the Apple steps' 130 rows after them.
            patch.setattr(daily_replay, "MAX_INPUT_RECORDS", 100)
        replies = [await read_health(sessions, query, settings=settings) for _ in range(2)]
        other = await read_health(sessions, query, settings=keyed_settings())
    assert dumps(replies[0], sort_keys=True) == dumps(replies[1], sort_keys=True)
    derived = replies[0]["derived"]
    assert derived["detail"] == "summary", derived["detail"]

    def counted(reply):
        [card] = reply["derived"]["days"]
        assert card["state"] == "current", card
        return {
            (row["metric"], row.get("provider", "GOOGLE")): row.get("observation_count")
            for row in card["result"]["streams"]
        }

    counts = counted(replies[0])
    assert counts == {
        ("resting_bpm", "GOOGLE"): 1,
        ("spo2", "GOOGLE"): 0,
        ("hrv_ms", "GOOGLE"): 2,
        ("sleep_seconds", "GOOGLE"): 91,
        ("steps", "APPLE"): None if case == "refused" else 1,
        ("resting_bpm", "APPLE"): 1,
    }, counts
    # The summary vector before any normalization, by date, stream identity and position:
    # the producer's order (Google streams by sorted key, then the direct streams by
    # metric, provider and source), each position once.
    from support.daily_neutrality import summary_counts

    vector = summary_counts(replies[0])
    google = [row for row in vector if row[2] == "GOOGLE"]
    direct = [row for row in vector if row[2] != "GOOGLE"]
    order = sorted(google, key=lambda row: (row[1], row[3], row[4]))
    order += sorted(direct, key=lambda row: (row[1], row[2], row[3]))
    assert [row[:5] for row in vector] == [row[:5] for row in order], vector
    assert [row[5] for row in vector] == list(range(6)), vector
    [card] = derived["days"]
    [profile] = card["result"]["manual_profile"]
    assert profile["observation_count"] == 1
    if case == "refused":
        # Only the count is omitted: the stream itself is the cached build's.
        [apple] = [
            row
            for row in card["result"]["streams"]
            if (row["metric"], row.get("provider")) == ("steps", "APPLE")
        ]
        assert apple["value"] == 65 and "observation_count" not in apple, apple
    # The keyed transfer: another key, the same counts and the same transfer receipt;
    # the keyed evidence itself differs.
    assert counted(other) == counts
    receipt = describe_result(query, replies[0], True)
    assert describe_result(query, other, True) == receipt
    [other_card] = other["derived"]["days"]
    digest = card["result"]["selected"]["resting_bpm"]["evidence"]["digest"]
    assert other_card["result"]["selected"]["resting_bpm"]["evidence"]["digest"] != digest
    if case == "refused":
        await _refused_count_value_is_proven(sessions, query, settings)


async def _refused_count_value_is_proven(sessions, query, settings):
    """A refused count is not a refused value: the Apple step stream stays current without
    its count only because this request's live direct read proves the whole aggregate and
    its evidence. The same stored stream changed from 65 to 99 is delivered stale."""
    from app.services.interpretation import daily_replay
    from app.services.umay.codex_health import read_health

    def forged(result):
        [apple] = [
            group
            for group in result["streams"]
            if (group["metric"], group.get("provider")) == ("steps", "APPLE")
        ]
        assert apple["value"] == 65, apple
        apple["value"] = 99

    await _forge_cached_result(sessions, forged)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_replay, "MAX_INPUT_RECORDS", 100)
        reply = await read_health(sessions, query, settings=settings)
    [card] = reply["derived"]["days"]
    assert card["state"] == "stale" and card["result"] is None, card
    assert '"value": 99' not in dumps(reply), reply


SELECTED_PROOF_CASES = (
    "64-outside",
    "65-outside",
    "65-inside",
    "count",
    "digest",
    "prefix",
    "complete",
    "incomplete",
    "method",
    "source",
    "value",
    "version",
    "subset",
)


def _corrupt_selected_steps(case, cell, members):
    from app.core.plugin_evidence_codec import evidence_for

    evidence = cell["evidence"]
    if case == "count":
        evidence["count"] += 1
    elif case == "digest":
        evidence["digest"] = "0" * 64
    elif case == "prefix":
        evidence["ids"][0], evidence["ids"][1] = evidence["ids"][1], evidence["ids"][0]
    elif case == "complete":
        evidence["complete"] = not evidence["complete"]
    elif case == "incomplete":
        evidence["complete"] = False
    elif case == "method":
        cell["method_version"] = "google/steps/interval_prorated/2"
    elif case == "source":
        cell["selected"]["source"] = "HEALTH_KIT"
    elif case == "value":
        cell["value"] = cell["value"] + 1
    elif case == "version":
        identifier, _ = members[0].rsplit(".", 1)
        evidence["ids"][0] = identifier + "." + "f" * 64
    elif case == "subset":
        # A complete but proper subset with its own valid digest.
        proof = evidence_for(members[:64])
        cell["evidence"] = {
            "ids": list(proof.ids),
            "count": proof.count,
            "digest": proof.digest,
            "complete": proof.complete,
        }
        cell["value"] = 64


async def check_selected_steps_prove_all_links_and_own_overlap(sessions, case):
    """S1.11: the selected cell is verified whole against the request's replay and its
    sealed winner (value, method, field, source, version, count, digest, ordered prefix,
    completeness), with every selected link proven; selected reasons come from the
    selected links only. A raw-only 1e100 without a normalized row overlaps the
    scientific union (inside the first hour) but never the selected projection. A local
    mismatch withdraws the value: no recovered ID, value or digest."""
    from app.core.plugin_evidence_codec import evidence_for
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings
    from support.selection_oracle import KeyedOracle

    count = 64 if case.startswith("64") or case == "incomplete" else 65
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(count)),
    )
    start = T0 + (timedelta(minutes=30) if case.endswith("inside") else timedelta(hours=5))
    stats = await store(sessions, "steps", steps("raw-only", 1e100, start))
    assert stats.normalized == 0
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    members = sorted(
        raw_reference("google", row.id, row.payload_hash)
        for row in rows
        if not row.google_data_point_id.endswith("/raw-only")
    )
    settings = apple_settings("google")
    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC", "metric": "steps"}

    async def baseline(**args):
        return await read_health(
            sessions, query | {"action": "baseline", **args}, settings=settings
        )

    selected = await baseline(basis="selected")
    if case in {"64-outside", "65-outside", "65-inside"}:
        [row] = selected["summaries"]
        assert row["value"] == count
        assert sorted(item["record"] for item in row["evidence"]) == members
        assert row["evidence_digest"] == KeyedOracle(settings).digest(evidence_for(members).digest)
        # The raw-only input is not a selected link: no selected overlap.
        assert "overlapping_intervals" not in row["reason_codes"], row["reason_codes"]
        [scientific] = (await baseline())["summaries"]
        assert ("overlapping_intervals" in scientific["reason_codes"]) is case.endswith("inside"), (
            scientific
        )
        return
    assert [row["value"] for row in selected["summaries"]] == [count]

    def corrupt(result):
        _corrupt_selected_steps(case, result["selected"]["steps"], members)

    await _forge_cached_result(sessions, corrupt)
    withdrawn = await baseline(basis="selected")
    assert withdrawn["summaries"] == [], (case, withdrawn)
    cells = withdrawn["selected_interpretation"]["cells"]
    assert cells == [
        {"date": str(DAY), "metric": "steps", "missing_reason": "selected_evidence_unavailable"}
    ], (case, cells)
    # The default read never attaches the unverified cell's value or evidence.
    default = await baseline()
    attached = default.get("selected_interpretation", {}).get("cells", [])
    assert all("value" not in cell and "evidence_digest" not in cell for cell in attached)


async def _forge_cached_result(sessions, change):
    from app.models.derived import DerivedDay

    async with sessions.begin() as session:
        for row in (await session.scalars(select(DerivedDay))).all():
            if row.method.startswith(f"{SELECTED_METHOD}:") and row.day == DAY:
                result = loads(dumps(row.result))
                change(result)
                row.result = result


SLEEP_RECOVERY_CASES = (
    "64",
    "65",
    "swap-proof",
    "duplicate",
    "remove",
    "value",
    "key",
    "session-id",
    "method",
    "role",
    "awake-correction",
    "apple-writer",
    "apple-writer-reversed",
    "choice-savepoint",
)


def _corrupt_sleep(case, sleep, skipped):
    from app.core.plugin_evidence_codec import evidence_for

    rows = sleep["sessions"]
    if case == "swap-proof":
        proof = evidence_for([skipped])
        rows[0]["evidence"] = {
            "ids": list(proof.ids),
            "count": proof.count,
            "digest": proof.digest,
            "complete": proof.complete,
        }
    elif case == "duplicate":
        rows.insert(1, dict(rows[1]))
    elif case == "remove":
        rows.pop(1)
    elif case == "value":
        rows[1]["value"] = rows[1]["value"] + 60
    elif case == "key":
        rows[1]["key"] = rows[2]["key"][:-1] + ("0" if rows[2]["key"][-1] != "0" else "1")
    elif case == "session-id":
        rows[1]["session_id"] = rows[2]["session_id"]
    elif case == "method":
        rows[1]["method_version"] = "google/sleep/minutes_asleep/2"
    elif case == "role":
        rows[1]["role"] = "main" if rows[1]["role"] != "main" else "additional"


async def check_selected_sleep_recovers_projected_subset_at_65(sessions, case):
    """S1.13: 64 or 65 FITBIT sessions 00-04 and a 06-07 nap whose deep stage of -1 s
    skips its normalization: the scientific stream holds every session (18000 s) and the
    selected sleep only the projected ones (14400 s), with each listed session matched to
    the replay's own by identity and proof. Swapping in the skipped proof, a duplicated or
    removed session, a changed value, key, session ID, method or role each withdraws the
    day (selected_evidence_unavailable), never a recovered pool."""
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings

    if case.startswith("apple-writer"):
        await _apple_writer_ranks(sessions, reversed_ranks=case.endswith("reversed"))
        return
    if case in {"awake-correction", "choice-savepoint"}:
        await _sleep_correction_and_savepoint(sessions, case)
        return
    count = 64 if case == "64" else 65
    await store(
        sessions,
        "sleep",
        *(sleep(f"admitted-{i:02}", T0, T0 + timedelta(hours=4)) for i in range(count)),
    )
    nap = T0 + timedelta(hours=6)
    stats = await store(
        sessions,
        "sleep",
        sleep(
            "nap",
            nap,
            nap + timedelta(hours=1),
            summary={"minutesAsleep": 60},
            stages=[{"stage": "deep", "duration": "-1s"}],
        ),
    )
    assert stats.normalized == 0, "the nap must be a real normalization skip"
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    [skipped] = [
        raw_reference("google", row.id, row.payload_hash)
        for row in rows
        if row.google_data_point_id.endswith("/nap")
    ]
    settings = apple_settings("google")
    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}

    async def read(**args):
        return await read_health(sessions, query | args, settings=settings)

    if case in {"64", "65"}:
        [scientific] = (await read(action="sleep"))["summaries"]
        assert (scientific["value"], len(scientific["evidence"])) == (18000, count + 1)
        for _ in range(2):
            [selected] = (await read(action="sleep", basis="selected"))["summaries"]
            assert (selected["state"], selected["total_seconds"]) == ("listed", 14400)
            assert len(selected["sessions"]) == selected["total_evidence"]["count"] == count
            assert selected["total_evidence"]["complete"] is (count <= 64)
        [baseline] = (await read(action="baseline", basis="selected", metric="sleep_seconds"))[
            "summaries"
        ]
        assert baseline["value"] == 14400
        return
    [before] = (await read(action="sleep", basis="selected"))["summaries"]
    assert before["state"] == "listed"

    def corrupt(result):
        _corrupt_sleep(case, result["sleep"], skipped)

    await _forge_cached_result(sessions, corrupt)
    [after] = (await read(action="sleep", basis="selected"))["summaries"]
    assert after == {
        "kind": "selected_sleep_issue",
        "date": str(DAY),
        "state": "uncertain",
        "reason": "selected_evidence_unavailable",
    }, (case, after)


async def _selected_sleep(sessions, settings):
    from app.services.umay.codex_health import read_health

    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    query |= {"action": "sleep", "basis": "selected"}
    answer = await read_health(sessions, query, settings=settings)
    assert "summaries" in answer, answer
    [found] = answer["summaries"]
    return found


_WITHDRAWN = {
    "kind": "selected_sleep_issue",
    "date": str(DAY),
    "state": "uncertain",
    "reason": "selected_evidence_unavailable",
}


async def _apple_writer_ranks(sessions, *, reversed_ranks):
    """Two Apple nights with equal ends under opposite writer ranks: the writer's own
    order assigns main and additional (never a session-ID tie break), each listed
    session matched to the replay's; a swapped role withdraws the day."""
    from support.daily_validity_sleep import add_projections, apple_settings, projection

    start, stop = T0 + timedelta(hours=1), T0 + timedelta(hours=4)
    await add_projections(
        sessions,
        [
            projection("x", start, stop, source_record_id="hae:x:night", duration_seconds=10800),
            projection("y", start, stop, source_record_id="hae:y:night", duration_seconds=14400),
        ],
        reversed_ranks,
    )
    settings = apple_settings()
    listed = await _selected_sleep(sessions, settings)
    assert (listed["state"], listed["total_seconds"]) == ("listed", 10800), listed
    assert [(row["role"], row["asleep_seconds"]) for row in listed["sessions"]] == [
        ("main", 10800),
        ("additional", 10800),
    ]
    assert listed["main_session_id"] == listed["sessions"][0]["session_id"]
    await _forge_cached_result(sessions, lambda result: _corrupt_sleep("role", result["sleep"], ""))
    assert await _selected_sleep(sessions, settings) == _WITHDRAWN


async def _sleep_correction_and_savepoint(sessions, case):
    """65 FITBIT nights and a correction night. ``awake-correction``: an awake stage of
    3601 s skips the correction (65 listed); the real correction to 0 s admits it (66
    listed, a new version); a card that still carries the old version's proof for it
    withdraws the day. ``choice-savepoint``: the read's choice lookup fails inside its
    savepoint (a real failing statement); the outer read continues and the day stays
    uncertain, never listed without its choice; a fresh read lists it again."""
    from app.services.dashboard_views import selected_build
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings("google")
    await store(
        sessions,
        "sleep",
        *(sleep(f"admitted-{i:02}", T0, T0 + timedelta(hours=4)) for i in range(65)),
    )

    async def correction(duration):
        await store(
            sessions,
            "sleep",
            sleep(
                "correction",
                T0,
                T0 + timedelta(hours=1),
                stages=[{"stage": "awake", "duration": duration}],
            ),
        )
        async with sessions() as session:
            rows = (await session.scalars(select(RawHealthData))).all()
        return [
            raw_reference("google", row.id, row.payload_hash)
            for row in rows
            if row.google_data_point_id.endswith("/correction")
        ][-1]

    if case == "choice-savepoint":
        # Prepared without the failure: only the read's own lookup fails.
        before = await _selected_sleep(sessions, settings)
        assert (before["state"], len(before["sessions"])) == ("listed", 65), before
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(selected_build, "latest_choice_events", _failing_choice_lookup)
            # The outer read continues; the day stays uncertain (no choice key).
            assert await _selected_sleep(sessions, settings) == _WITHDRAWN
        assert await _selected_sleep(sessions, settings) == before
        return
    old = await correction("3601s")
    listed = await _selected_sleep(sessions, settings)
    assert (listed["state"], len(listed["sessions"]), listed["total_seconds"]) == (
        "listed",
        65,
        14400,
    ), listed
    new = await correction("0s")
    assert new != old
    corrected = await _selected_sleep(sessions, settings)
    assert (corrected["state"], len(corrected["sessions"])) == ("listed", 66), corrected
    assert corrected["total_evidence"] != listed["total_evidence"]

    def stale_version(result):
        from app.core.plugin_evidence_codec import evidence_for

        for row in result["sleep"]["sessions"]:
            if new in row["evidence"]["ids"]:
                proof = evidence_for([old])
                row["evidence"] = {
                    "ids": list(proof.ids),
                    "count": proof.count,
                    "digest": proof.digest,
                    "complete": proof.complete,
                }

    await _forge_cached_result(sessions, stale_version)
    assert await _selected_sleep(sessions, settings) == _WITHDRAWN


# The oxygen sweep: the diagnostic-only method's day relative to D.
OXYGEN_OFFSETS = (-15, -14, -1, 0, 1)
SUPPORT_CASES = (
    "raw-only",
    "projected",
    *(f"oxygen{offset:+d}" for offset in OXYGEN_OFFSETS),
    "equal-fields",
)


async def check_selected_support_ignores_only_unprojected_overlap(sessions, case):
    """S1.12: support and display stay on the verified basis.

    Steps: fifteen complete days (1400 + n on D-n, 3000 on D) and on D-1 one hour more.
    A raw-only 1e100 hour (no normalized row) overlaps only the scientific union:
    selected keeps 14 support days and stays eligible (a recommendation for D), and
    pairs 15 days with resting heart rate; scientific has 13, is ineligible, has no
    recommendation and pairs 14. A projected overlap (a normalized hour) reduces
    selected to 13 / 14 as well. Oxygen: 95 with method A on D and a diagnostic-only
    method B on D+offset; the scientific bases break exactly for -14 and -1 (inside the
    14-day lookback, before D), the dashboard's 56-day band also for -15; selected never
    (its own regime). Equal fields: one HRV record per day with RMSSD and deep-sleep
    RMSSD, both 50 on D (equal values and digests, different fields); the displayed
    deep-sleep winner matches exactly its own legacy row by its sealed links. Each case
    also reads the plain and displayed dashboard baseline."""
    from app.services.umay.codex_health import read_health
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings("google")
    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    if case.startswith("oxygen"):
        await _support_oxygen(sessions, int(case[6:]), settings, query)
        return
    if case == "equal-fields":
        await _support_equal_fields(sessions, settings, query)
        return
    for offset in range(15):
        start = T0 - timedelta(days=offset)
        count = 3000 if offset == 0 else 1400 + offset
        await store(
            sessions, "steps", steps(f"day-{offset:02}", count, start, start + timedelta(days=1))
        )
    await resting_days(sessions, 15)
    previous = T0 - timedelta(days=1) + timedelta(hours=9)
    extra = steps("hour", 1e100 if case == "raw-only" else 60, previous)
    stats = await store(sessions, "steps", extra)
    assert stats.normalized == (case == "projected")
    query |= {"metric": "steps", "lookback_days": 14}
    expected = {
        "raw-only": {None: (13, False), "streams": (13, False), "selected": (14, True)},
        "projected": {None: (13, False), "streams": (13, False), "selected": (13, False)},
    }[case]
    for basis, (support, eligible) in expected.items():
        args = {"basis": basis} if basis else {}
        for action in ("baseline", "analyze"):
            reply = await read_health(
                sessions, query | {"action": action, **args}, settings=settings
            )
            [row] = reply["summaries"]
            assert (row["support_days"], row["eligible"]) == (support, eligible), (
                case,
                basis,
                action,
                row["support_days"],
                row["eligible"],
                row["reason_codes"],
            )
            if action == "analyze":
                # A recommendation only from an eligible verified row (D is the maximum).
                found = [(c["summary_index"], c["evidence_dates"][0]) for c in reply["candidates"]]
                assert found == ([(0, str(DAY))] if eligible else []), (case, basis, found)
        pairs = await _relationship_pairs(sessions, settings, basis)
        assert pairs == support + 1, (case, basis, pairs)
    # The dashboard band is scientific on both forms; the displayed winner is matched to
    # its own legacy row by its sealed links (56-day lookback: 13 support days).
    plain, displayed, position = await _dashboard_support(sessions, settings, "steps")
    steps_rows = [(row["metric"], row["support_days"]) for row in plain if row["metric"] == "steps"]
    assert steps_rows == [("steps", 13)]
    assert displayed[position]["support_days"] == 13 and displayed[position]["value"] == 3000


async def resting_days(sessions, days):
    await store(
        sessions,
        REST,
        *(
            summary(REST, f"rest-{n:02}", day=DAY - timedelta(days=n), beatsPerMinute=55 + n % 5)
            for n in range(days)
        ),
    )


async def _relationship_pairs(sessions, settings, basis):
    """Lag-0 support pairs of steps with resting heart rate over D-14 .. D."""
    from app.services.umay.codex_health import read_health

    query = {
        "action": "relationship",
        "start_date": str(DAY - timedelta(days=14)),
        "end_date": str(DAY),
        "timezone": "UTC",
        "metric": "steps",
        "other_metric": "resting_bpm",
    }
    reply = await read_health(
        sessions, query | ({"basis": basis} if basis else {}), settings=settings
    )
    [pairs] = [row["support_pairs"] for row in reply["summaries"] if row["lag_days"] == 0]
    return pairs


async def _dashboard_support(sessions, settings, metric):
    """The plain dashboard baseline rows, the displayed one's rows and the displayed
    metric's row position (always present: the winner matched its own row)."""
    from app.services.dashboard_views import selected_build_context
    from app.services.dashboard_views.dashboard import DashboardQuery, dashboard_data
    from app.services.interpretation import dashboard_baseline

    context = selected_build_context(settings)
    await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", context=context)
    async with sessions() as session:
        board = await dashboard_data(
            session,
            query=DashboardQuery(DAY, 1, "UTC"),
            settings=settings,
            include_selected_sources=True,
        )
    [row] = board["days"]
    shown = dashboard_baseline.DisplayedSource.model_validate(row["sources"][metric]["selected"])
    claim = dashboard_baseline.DisplayedSelection(board["selection_key"], {metric: shown})
    positions: dict = {}
    async with sessions() as session:
        plain = await dashboard_baseline.dashboard_baseline(session, DAY, "UTC", context=context)
        checked = await dashboard_baseline.dashboard_baseline(
            session, DAY, "UTC", context=context, displayed=claim, row_indices=positions
        )
    assert plain["state"] == checked["state"] == "ready", (plain, checked)
    assert checked.get("not_comparable", {}) == {}, checked
    return plain["rows"], checked["rows"], positions[metric]


async def _support_oxygen(sessions, offset, settings, query):
    from app.services.umay.codex_health import read_health

    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                f"day-{n:02}",
                day=DAY - timedelta(days=n),
                averagePercentage=95 - n % 3,
                measurementMethod="A",
            )
            for n in range(1, 15)
        ),
        summary(kind, "current", averagePercentage=97, measurementMethod="A"),
        summary(
            kind,
            "other",
            day=DAY + timedelta(days=offset),
            averagePercentage=None,
            measurementMethod="B",
        ),
    )
    breaks = offset in (-14, -1)
    query |= {"metric": "spo2", "lookback_days": 14}
    for basis in (None, "streams", "selected"):
        args = {"basis": basis} if basis else {}
        for action in ("baseline", "analyze"):
            reply = await read_health(
                sessions, query | {"action": action, **args}, settings=settings
            )
            [row] = [row for row in reply["summaries"] if row["value"] is not None]
            found = (
                row["value"],
                row["support_days"],
                row["eligible"],
                "definition_or_method_break" in row["reason_codes"],
            )
            assert found == (97, 14, True, breaks and basis != "selected"), (offset, basis, found)
            diagnostic = [row for row in reply["summaries"] if row["value"] is None]
            # The diagnostic-only method is its own (scientific) row only on its own date.
            assert len(diagnostic) == (offset == 0 and basis != "selected"), (basis, diagnostic)
            if action == "analyze":
                index = reply["summaries"].index(row)
                assert [c["summary_index"] for c in reply["candidates"]] == [index]
    plain, displayed, position = await _dashboard_support(sessions, settings, "spo2")
    shown = displayed[position]
    assert (shown["value"], shown["support_days"]) == (97, 14), shown
    band_break = -15 <= offset < 0
    assert ("definition_or_method_break" in shown["reason_codes"]) is band_break, shown
    assert [row["value"] for row in plain] == [row["value"] for row in displayed]


async def _support_equal_fields(sessions, settings, query):
    from app.services.umay.codex_health import read_health

    kind = "daily-heart-rate-variability"
    await store(
        sessions,
        kind,
        *(
            summary(
                kind,
                f"day-{n:02}",
                day=DAY - timedelta(days=n),
                rmssd=50 if n == 0 else 76 + n % 7,
                deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=(
                    50 if n == 0 else 32 + n % 7
                ),
            )
            for n in range(15)
        ),
    )
    reply = await read_health(
        sessions,
        query | {"action": "baseline", "metric": "hrv_ms", "lookback_days": 14},
        settings=settings,
    )
    rows = sorted((row["definition"].split(":")[0], row["value"]) for row in reply["summaries"])
    assert rows == [("daily_rmssd", 50), ("deep_sleep_rmssd", 50)], rows
    plain, displayed, position = await _dashboard_support(sessions, settings, "hrv_ms")
    assert plain == displayed
    # Equal values and digests: only the winner's own links (its deep-sleep field) match.
    shown = displayed[position]
    assert shown["definition"].startswith("deep_sleep_rmssd:"), shown
    assert (shown["value"], shown["support_days"]) == (50, 14), shown
    assert [row["value"] for row in displayed] == [50, 50]
