"""The year-long body series on PostgreSQL, over an archive that is mostly heart-rate rows.

Every statement for the year, the month and the profile is explained with its own parameters.
No plan may scan the raw table sequentially or exceed the row bound at any node, counting
output and discarded rows.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from derived_records import store
from fastapi import FastAPI
from profile_records import measurement
from sqlalchemy import event, text
from test_apple_precedence import config

from app.api.dashboard import dashboard_settings, router
from app.db.session import get_session
from app.services.dashboard_views.dashboard_body import POINT_LIMIT
from app.services.dashboard_views.dashboard_profile import ROWS_PER_GROUP

pytestmark = pytest.mark.integration

END = date(2026, 9, 29)
LAST = datetime(2026, 9, 29, 6, tzinfo=UTC)
HEART_ROWS = 250_000  # one a minute: seven in eight raw rows, as in a real archive
MANUAL_ROWS = 33_000  # per metric, every 175 minutes: 3,000 in the window, ten years before it
FAT_ROWS = 5_200  # every 7 hours: 1,250 in the window, three years before it
WEIGHT_ROWS = 600  # every 14 hours: all but a few in the window
INVALID_WEIGHTS = 30_000  # every 15 minutes in the window, from the hundredth weight back
ROW_BOUND = (POINT_LIMIT + 1) * ROWS_PER_GROUP + 1  # including the row that finds the floor
# One civil day of heart rate at one a minute is the most a statement of the day's page may read.
PROFILE_ROW_BOUND = 24 * 60 + 1
ROW_REMOVALS = (
    "Rows Removed by Filter",
    "Rows Removed by Join Filter",
    "Rows Removed by Index Recheck",
)

RAW = (
    "INSERT INTO raw_health_data (id, google_data_point_id, data_type, source_start_time, "
    "source_end_time, raw_json, payload_hash, first_seen_at, last_seen_at, is_quarantined, "
    "created_at, updated_at) SELECT gen_random_uuid(), {key} || n, '{kind}', {at}, {at}, "
    "json_build_object({body}), md5(n::text) || md5(n::text), now(), now(), false, now(), now() "
    "FROM generate_series(1, :rows) AS n"
)


async def seed(sessions) -> None:
    heart = {"last": LAST, "rows": HEART_ROWS}
    invalid = {"last": LAST - timedelta(hours=1400), "rows": INVALID_WEIGHTS}
    at = "CAST(:last AS timestamptz) - n * interval '{} minute'"
    async with sessions.begin() as session:
        body = "'heartRate', json_build_object('beatsPerMinute', 60 + n % 60)"
        sql = RAW.format(key="'heart-'", kind="heart-rate", at=at.format(1), body=body)
        await session.execute(text(sql), heart)
        body = "'weight', json_build_object('weightGrams', -1, 'sampleTime', "
        body += f"json_build_object('physicalTime', {at.format(15)}))"
        sql = RAW.format(key="'invalid-'", kind="weight", at=at.format(15), body=body)
        await session.execute(text(sql), invalid)
        # The normalized rows an earlier, valid payload left behind.
        await session.execute(
            text(
                "INSERT INTO weight (id, google_data_point_id, provider, timestamp, kilograms, "
                "is_quarantined, created_at, updated_at) SELECT gen_random_uuid(), "
                f"'invalid-' || n, 'GOOGLE', {at.format(15)}, 70, false, now(), now() "
                "FROM generate_series(1, :rows) AS n"
            ),
            invalid,
        )
        for metric in ("height", "muscle"):
            await session.execute(
                text(
                    "INSERT INTO manual_measurements (id, metric, value, measured_at) "
                    f"SELECT gen_random_uuid(), '{metric}', 60 + n % 400 / 10.0, "
                    "CAST(:last AS timestamptz) - n * interval '175 minute' "
                    "FROM generate_series(0, :rows - 1) AS n"
                ),
                {"last": LAST, "rows": MANUAL_ROWS},
            )
    for kind, field, rows, hours, value in (
        ("body-fat", "percentage", FAT_ROWS, 7, 20),
        ("weight", "weightGrams", WEIGHT_ROWS, 14, 70000),
        ("height", "heightMillimeters", 3, 24 * 300, 1700),
    ):
        await store(
            sessions,
            kind,
            *(
                measurement(
                    kind, field, f"{kind}{i}", value + i % 7, LAST - timedelta(hours=hours * i)
                )
                for i in range(rows)
            ),
        )
    async with sessions.begin() as session:
        await session.execute(text("ANALYZE"))


def nodes(plan: dict) -> Iterator[dict]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from nodes(child)


def inspect_plan(root: dict, bound: int = ROW_BOUND) -> tuple[list[str], list[str]]:
    """Report each node's output and rejected rows, and check its total over all loops."""
    details, violations = [], []
    for node in nodes(root):
        # EXPLAIN reports row counts as averages per loop.
        loops = node["Actual Loops"]
        returned = node["Actual Rows"] * loops
        removed = sum(node.get(field, 0) for field in ROW_REMOVALS) * loops
        examined = returned + removed
        table, kind = node.get("Relation Name", ""), node["Node Type"]
        name = f"{kind} {table} {node.get('Index Name', '')}".strip()
        details.append(
            f"   {name}: {returned:g} returned, {removed:g} removed, {examined:g} examined "
            f"({loops} loops, {node['Actual Total Time']:.2f} ms/loop)"
        )
        if table == "raw_health_data" and kind == "Seq Scan":
            violations.append(f"{name}: sequential scan of the raw table")
        if examined > bound:
            violations.append(f"{name}: {examined:g} examined rows exceed {bound}")
    return details, violations


async def test_year_window_reads_bounded_rows_and_never_scans_the_raw_table(pg_sessions) -> None:
    await seed(pg_sessions)
    engine = pg_sessions.kw["bind"].sync_engine
    captured: list[tuple[str, object]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("SET "):
            captured.append((statement, parameters))

    async def session():
        async with pg_sessions() as opened:
            yield opened

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[dashboard_settings] = lambda: config("apple,google")
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        window = {"end_date": str(END), "timezone": "Europe/Istanbul"}
        event.listen(engine, "before_cursor_execute", capture)
        try:
            started = time.perf_counter()
            response = await client.get("/api/dashboard/body", params={**window, "days": 366})
            seconds = time.perf_counter() - started
            year = len(captured)
            # A window that no metric fills: every source is also read before it.
            month = await client.get("/api/dashboard/body", params={**window, "days": 30})
            both = len(captured)
            # The profile needs one instant per source, however long the history behind it is.
            profile = (await client.get("/api/dashboard", params={**window, "days": 1})).json()
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert response.status_code == 200, response.text
    metrics = response.json()["metrics"]
    for metric in ("height", "body_fat", "muscle"):
        assert len(metrics[metric]["points"]) == POINT_LIMIT and metrics[metric]["truncated"]
    # The rows read end among the invalid weights; the valid ones newer than that are listed.
    assert 100 < len(metrics["weight"]["points"]) < WEIGHT_ROWS
    assert metrics["weight"]["truncated"] and metrics["weight"]["before"] is None
    for metric, series in metrics.items():
        shown = profile["profile"][metric]
        assert series["points"][-1]["measured_at"] == shown["measured_at"]
        assert series["points"][-1]["value"] == shown["value"]

    for metric, series in month.json()["metrics"].items():
        assert series["before"] and not series["truncated"], metric

    report = [f"route: {seconds:.3f} s, {year} statements, {HEART_ROWS} heart rows"]
    violations = []
    async with pg_sessions() as session:
        connection = await session.connection()
        await connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_custom_plan")
        for index, (statement, parameters) in enumerate(captured):
            explained = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {statement}", parameters
            )
            [plan] = (
                json.loads(value) if isinstance(value := explained.scalar_one(), str) else value
            )
            period = "year" if index < year else "month" if index < both else "profile"
            label = f"{period} statement {index}"
            report.append(f"\n-- {label}: {plan['Execution Time']:.2f} ms\n{statement}")
            details, issues = inspect_plan(
                plan["Plan"], ROW_BOUND if index < both else PROFILE_ROW_BOUND
            )
            report.extend(details)
            violations.extend(f"{label}: {issue}" for issue in issues)
            assert plan["Execution Time"] < 2000, "\n".join(report)
    print("\n" + "\n".join(report))
    assert any("raw_health_data" in statement for statement, _ in captured)
    assert not violations, "\n".join([*violations, *report])
    assert year <= 28 and both - year <= 28, "\n".join(report)
    bodies = [s for s, _ in captured[both:] if "raw_json" in s and "source_start_time DESC" in s]
    assert len(bodies) == 3, "\n".join(report)  # one page each of weight, height and body fat


@pytest.mark.parametrize(
    ("kind", "relation", "rows", "loops", "removed", "examined"),
    [
        ("Index Scan", "weight", 30_000, 1, {}, 30_000),
        ("Index Scan", "weight", 0, 1, {"Rows Removed by Filter": 30_000}, 30_000),
        ("Index Scan", "raw_health_data", 1, 3, {"Rows Removed by Filter": 2_000}, 6_003),
        ("Nested Loop", "", 5, 2, {"Rows Removed by Join Filter": 2_000}, 4_010),
        (
            "Bitmap Heap Scan",
            "weight",
            1_000,
            2,
            {"Rows Removed by Index Recheck": 985, "Rows Removed by Filter": 18},
            4_006,
        ),
    ],
    ids=["weight-output", "empty-weight-read", "repeated-filter", "join-filter", "index-recheck"],
)
def test_plan_detects_excess_rows(kind, relation, rows, loops, removed, examined):
    child = {
        "Node Type": kind,
        "Relation Name": relation,
        "Actual Rows": rows,
        "Actual Loops": loops,
        "Actual Total Time": 0.1,
        **removed,
    }
    root = {
        "Node Type": "Aggregate",
        "Actual Rows": 1,
        "Actual Loops": 1,
        "Actual Total Time": 0.1,
        "Plans": [child],
    }
    details, violations = inspect_plan(root)
    assert len(violations) == 1
    assert f"{examined} examined rows exceed {ROW_BOUND}" in violations[0]
    assert f"{rows * loops} returned, {examined - rows * loops} removed" in details[1]


def test_plan_keeps_the_existing_row_boundary_and_raw_scan_guard():
    plan = {
        "Node Type": "Index Scan",
        "Relation Name": "weight",
        "Actual Rows": 1,
        "Rows Removed by Filter": ROW_BOUND - 1,
        "Actual Loops": 1,
        "Actual Total Time": 0.1,
    }
    assert inspect_plan(plan)[1] == []
    raw_scan = {**plan, "Node Type": "Seq Scan", "Relation Name": "raw_health_data"}
    assert inspect_plan(raw_scan)[1] == [
        "Seq Scan raw_health_data: sequential scan of the raw table"
    ]
