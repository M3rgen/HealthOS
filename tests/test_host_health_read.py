"""Host daily selection and optional evidence leave the legacy dashboard intact."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from apple_norm_records import hae_metric, quantity, sleep
from derived_records import sleep as sleep_record
from derived_records import steps, store, summary
from identity_records import fitbit, phone
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_apple_readers import ingest

from app.core import plugin_health_contract as health
from app.core.config import Settings
from app.core.normalization import payload_hash
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, HEALTH_KIT, garmin_record_key
from app.db.base import Base
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import HeartRateVariability, RestingHeartRate, SleepSession
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.plugin_health_context import _issue
from app.services.dashboard_views import dashboard_data
from app.services.dashboard_views import selected_read as selection_read
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection, ReadSnapshot
from app.services.dashboard_views.dashboard_daily import collect_days
from app.services.dashboard_views.host_health_read import HealthTrace, read_host_health
from app.services.identities import Policy
from app.services.interpretation import google_step_packets
from app.services.providers import active_archives
from app.services.readers import (
    BoundReader,
    CalendarRead,
    DailyHrvValue,
    DashboardQuery,
    DashboardSources,
    DashboardWindow,
    InputEvidence,
    PluginReaders,
    SleepInput,
    TracedArchiveReaders,
    health_evidence,
)
from app.services.readers import DailyRead as CoreDailyRead
from app.services.readers import DailyValue as CoreDailyValue

DAY = date(2044, 5, 17)
NOW = datetime(2044, 5, 20, tzinfo=UTC)


def at(hour):
    return datetime(2044, 5, 17, hour, tzinfo=UTC)


@pytest_asyncio.fixture
async def sqlite_sessions():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_untraced_dashboard_selects_and_bytes_match_base(sqlite_sessions):
    sessions = sqlite_sessions
    await ingest(
        sessions,
        quantity("RestingHeartRate", 43, "count/min", at(8), at(8)),
        quantity("HeartRateVariabilitySDNN", 41, "ms", at(8), at(8)),
        quantity("StepCount", 123, "count", at(8), at(9)),
        quantity("HeartRate", 97, "count/min", at(8), at(8)),
        sleep("AsleepCore", at(1), at(2)),
    )
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with sessions() as session:
            dashboard = await dashboard_data(
                session,
                query=DashboardQuery(DAY, 2, "UTC"),
                settings=Settings(_env_file=None, app_env="test", healthos_sources="apple"),
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert dashboard["days"][0]["resting_bpm"] == 43
    assert dashboard["days"][0]["hrv_ms"] == 41
    step_read, _ = await host_read(sessions, "steps")
    (step_day,) = step_read["rows"]
    async with sessions() as session:
        marked = await dashboard_data(
            session,
            query=DashboardQuery(DAY, 2, "UTC"),
            settings=Settings(_env_file=None, app_env="test", healthos_sources="apple"),
            include_selected_sources=True,
        )
    shown = marked["days"][0]["sources"]["steps"]["selected"]
    assert {key: value for key, value in shown.items() if key != "observation_id"} == {
        **step_day["selected"],
        "evidence_digest": step_day["evidence"]["digest"],
    }
    for day in marked["days"]:
        for metric, details in day["sources"].items():
            if day[metric] is not None:
                selected = details.pop("selected")
                assert selected.pop("evidence_digest")
                assert len(selected.pop("observation_id")) == 64
                assert selected == {"source": HEALTH_KIT, "provider": APPLE}
            else:
                assert "selected" not in details
    assert marked == dashboard
    assert dashboard.pop("selection_key") == selection_read.selection_key(
        Policy(),
        active_archives(Settings(_env_file=None, app_env="test", healthos_sources="apple")),
    )
    digest = hashlib.sha256(json.dumps(dashboard, default=str).encode()).hexdigest()
    sql_digest = hashlib.sha256("\n".join(sorted(statements)).encode()).hexdigest()
    # Measured before the daily validity change. Sort SQL because Apple has three independent scalar
    # queries whose order depends on Python's hash seed. The SQL text fixes the
    # exact selected columns without requiring the driver to expose result metadata.
    assert len(statements) == 33
    assert digest == "8662976ad8d7d07a62d370289f768edf88ef8cb48317c78e496b3ef024230f47"
    # 20261128_0051: the daily summary candidates are ordered by their last sighting only on
    # days with rival candidates (raw_health_data_seen); with the old ORDER BY
    # (source_start_time, last_seen_at) the statements hash to the earlier digest.
    # 2026-12-12 (part I, round 15): the raw heart read breaks ties at one instant by id
    # (ORDER BY source_start_time, id) and the raw daily step read meets its rows by start,
    # key and id through an ordering subquery; the other 31 statements are unchanged. Without
    # those two orders the statements hash to the earlier digest.
    # Daily validity, after the change: 19 of the 33 statements changed, none added or dropped,
    # the body digest above unchanged. Each was traced to its own original: Garmin daily
    # projection reads (8: steps, resting, HRV, SpO₂ twice each) by units A (typed publication
    # ids and binding columns), B and D (exact scalars, binary-collated order); Garmin sleep
    # reads (2) by unit C and the DEMO sleep order; Apple and Google sleep (3) by unit C; the
    # Google raw step read (retained payload text) by B; Google normalized steps by A and D;
    # the three Apple scalar reads by D; the Google daily summary relation by B, D, E2 (civil-day
    # candidates) and F (the remote arm reads google_summary_discordant_days; a remote summary
    # counts only under its own key). Putting the 19 originals back gives the earlier digest.
    # Body series (19 Dec 2026): the profile's sample and Apple weight reads select only time and
    # kilograms and both break a tie at one instant by record key (the sample read had no tie
    # order); the other 31 statements are unchanged. The two originals give the earlier digest.
    # Apple weight must read the entire newest group to detect conflicts. Restoring LIMIT
    # and OFFSET to that statement alone gives the earlier digest (c0254af6533e3914…).
    # Body read bounds: the two scalar quarantine probes carry OFFSET 0 and the
    # weight lookup uses a correlated EXISTS. The remaining 30 statements, the
    # query count and the dashboard bytes are unchanged (was b22ea374ec242980…).
    # The two scalar reads compute eligibility inside the ordered time window and
    # filter outside it to preserve the first source at a tie (was fe05306dcd382f3d…).
    # The five body reads give the record name and share one order, which no plan can change; the
    # two scalar reads need no ordered window for it. The other 28 statements, the query count
    # and the dashboard bytes are unchanged (was cdf5c0a0969b4e85…).
    # All of them but the single-row sample read ask for one page (was df44244e180ff392…).
    assert sql_digest == "dedb2a6c0eab57efe8e32031651811c9e9230614c09f82515c4524808b53f3e0"


RESTING = "daily-resting-heart-rate"
HRV = "daily-heart-rate-variability"


def settings(apple=True):
    return Settings(_env_file=None, app_env="test", healthos_sources="apple" if apple else "none")


def request(metric, *, first=DAY, until=None, zone="UTC", cutoff=NOW, coverage=False):
    result = {
        "metric": metric,
        "window": {
            "first": first.isoformat(),
            "until": (until or first + timedelta(days=1)).isoformat(),
            "timezone": zone,
        },
        "cutoff_at": cutoff.isoformat(),
    }
    if coverage:
        result["operation"] = "coverage"
    return result


async def host_read(
    sessions, metric, *, apple=True, policy=None, snapshot=CORE, include_roles=False, **kwargs
):
    state = HealthTrace()
    spec = request(metric, **kwargs)
    if include_roles:
        spec["include_roles"] = True
    async with sessions.begin() as session, database(session).readonly(session):
        reply = await read_host_health(
            session,
            spec,
            selection=ArchiveSelection(active_archives(settings(apple)), snapshot),
            policy=policy or Policy(),
            trace=state,
        )
        assert session.in_transaction()
        assert not session.new and not session.dirty and not session.deleted
    if metric == "sleep_sessions":
        ledger = health.ReceiptLedger(
            health.Invocation("example.sleep-fixture", 1, "fixture", "job")
        )
        issued = _issue(ledger, reply, state)
        assert health.decode_health(health.encode_health(issued)) == issued
    return reply, state


def google_raw_id(row):
    return f"raw.google.{row.id}.{row.payload_hash}"


def apple_raw_id(row):
    return f"raw.apple.{row.id}.{row.body_sha256}"


@pytest.mark.parametrize("first_source", ["FITBIT", GARMIN, HEALTH_KIT])
async def test_daily_matches_board_values_definitions_and_alternative_order(sessions, first_source):
    await store(
        sessions,
        HRV,
        summary(HRV, "relay", DAY, phone("com.example.synthetic"), rmssd=21),
        summary(HRV, "fitbit", DAY, fitbit("Synthetic band"), rmssd=0),
    )
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", 33, "ms", at(8)))
    async with sessions.begin() as session:
        session.add(
            HeartRateVariability(
                provider=GARMIN,
                google_data_point_id=f"synthetic:hrv:{DAY}",
                source_record_id=f"hrv:{DAY}",
                timestamp=at(0),
                rmssd=Decimal("29.25"),
            )
        )

    order = (
        first_source,
        *(code for code in ("FITBIT", GARMIN, HEALTH_KIT) if code != first_source),
    )
    policy = Policy(health=order)
    async with sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), settings=settings(), policy=policy
        )
    page, _ = await host_read(sessions, "hrv_ms", policy=policy)
    [row] = page["rows"]
    [day] = board["days"]
    source = day["sources"]["hrv_ms"]
    assert (row["value"], row["definition"], row["selected"]) == (
        day["hrv_ms"],
        day["hrv_definition"],
        {"source": source["source"], "provider": source["provider"]},
    )
    ranked = [(code, GARMIN if code == GARMIN else GOOGLE, "RMSSD") for code in order]
    ranked.insert(order.index(HEALTH_KIT) + 1, (HEALTH_KIT, APPLE, "SDNN"))
    ranked.remove(("FITBIT", GOOGLE, "RMSSD"))
    assert [
        (item["source"], item["provider"], item["hrv_definition"])
        for item in source["alternatives"]
    ] == ranked[1:]
    assert page["policy"] == {
        "version": "source_precedence/1",
        "category": "health",
        "order": order,
        "tie": "reader_order",
    }
    assert page["scope"] == {
        "reader": "dashboard_daily",
        "read_archives": ("google", "garmin", "demo", "apple"),
        "skipped": ({"archive": "fit", "reason": "no_daily_reader"},),
    }
    assert row["missing_reason"] is None and row["evidence"]["count"] == 1
    if first_source == GARMIN:
        assert row["method_version"] == "garmin/hrv_ms/legacy_normalized/1"
        assert row["evidence"]["ids"][0].startswith("projection.garmin.hrv.")


@pytest.mark.parametrize("value,present", [(0, False), (58, True)])
async def test_resting_presence_at_cutoff_controls_coverage(sessions, value, present):
    today = DAY + timedelta(days=2)
    await store(sessions, RESTING, summary(RESTING, "cutoff", today, beatsPerMinute=value))
    page, trace = await host_read(
        sessions,
        "resting_bpm",
        apple=False,
        until=today + timedelta(days=1),
        cutoff=at(11) + timedelta(days=2),
    )
    assert page["scope"]["skipped"] == (
        {"archive": "apple", "reason": "disabled"},
        {"archive": "fit", "reason": "no_daily_reader"},
    )
    assert page["coverage"] == {
        "kind": "selected_value_presence",
        "requested_days": 3,
        "closed_days": 2,
        "closed_with_value": 0,
        "partial_today": True,
        "today_with_value": present,
        "missing_days": ((DAY).isoformat(), (DAY + timedelta(days=1)).isoformat()),
    }
    first, second, current = page["rows"]
    assert len(trace.rows) == 3
    for row in (first, second) if present else page["rows"]:
        assert row["value"] is row["selected"] is row["method_version"] is row["definition"] is None
        assert row["missing_reason"] == "no_selected_measurement"
        assert row["evidence"] == health_evidence.evidence_summary(())
    assert current["unit"] == "bpm"
    if present:
        assert current["value"] == 58 and current["missing_reason"] is None
        assert current["definition"] == "resting_heart_rate"
        assert current["method_version"] == "google/resting_bpm/beatsPerMinute/1"
        assert len(trace.rows[-1].evidence.ids) == 1
    else:
        assert trace.rows[-1].evidence is None
    assert trace.rows[-1].row == current


async def test_google_correction_retains_uuid_and_old_archived_version(sessions):
    field = "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"
    await store(sessions, HRV, summary(HRV, "corrected", DAY, **{field: 15}))
    before, _ = await host_read(sessions, "hrv_ms")
    await store(sessions, HRV, summary(HRV, "corrected", DAY, **{field: 24}))
    after, _ = await host_read(sessions, "hrv_ms")
    [old], [new] = before["rows"], after["rows"]
    assert (old["value"], new["value"]) == (15, 24)
    assert new["method_version"] == f"google/hrv_ms/{field}/1"
    async with sessions() as session:
        [raw] = (await session.scalars(select(RawHealthData))).all()
        [version] = (await session.scalars(select(RawHealthDataVersion))).all()
        assert new["evidence"]["ids"] == (google_raw_id(raw),)
        assert old["evidence"]["ids"] == (f"raw.google.{raw.id}.{version.payload_hash}",)


@pytest.mark.parametrize(
    "state", ["deleted", "raw_quarantine", "normalized_quarantine", "superseded"]
)
async def test_google_trace_obeys_core_eligibility(sessions, state):
    preferred = summary(RESTING, "hidden", DAY, fitbit("Synthetic wrist"), beatsPerMinute=45)
    fallback = summary(RESTING, "winner", DAY, phone("com.example.synthetic"), beatsPerMinute=58)
    await store(sessions, RESTING, preferred, fallback)
    async with sessions.begin() as session:
        raws = {
            row.google_data_point_id: row for row in await session.scalars(select(RawHealthData))
        }
        hidden, visible = raws[preferred["name"]], raws[fallback["name"]]
        if state == "deleted":
            hidden.source_deleted_at = NOW
        elif state == "raw_quarantine":
            hidden.is_quarantined = True
        elif state == "normalized_quarantine":
            await session.execute(
                update(RestingHeartRate)
                .where(RestingHeartRate.google_data_point_id == preferred["name"])
                .values(is_quarantined=True)
            )
        else:
            session.add(
                RawHealthDataSupersession(
                    old_raw_id=hidden.id,
                    new_raw_id=visible.id,
                    data_type=RESTING,
                    old_google_data_point_id=preferred["name"],
                    new_google_data_point_id=fallback["name"],
                    reason="duplicate",
                    old_fingerprint="c" * 64,
                    new_fingerprint="c" * 64,
                    same_reading=True,
                    new_payload_hash=visible.payload_hash,
                )
            )
        expected_id = google_raw_id(visible)
    page, _ = await host_read(sessions, "resting_bpm")
    [row] = page["rows"]
    assert row["value"] == 58
    assert row["selected"] == {"source": HEALTH_KIT, "provider": GOOGLE}
    assert row["evidence"]["ids"] == (expected_id,)


async def test_apple_last_resting_and_distinct_sdnn_keep_only_contributors(sessions):
    hrv = [
        quantity("HeartRateVariabilitySDNN", 20, "ms", at(6) + timedelta(minutes=i))
        for i in range(65)
    ]
    duplicate = quantity("HeartRateVariabilitySDNN", 85, "ms", at(6), source="Synthetic alternate")
    resting = [
        quantity("RestingHeartRate", value, "count/min", at(hour))
        for hour, value in ((7, 54), (13, 61))
    ]
    await ingest(sessions, *hrv, duplicate, *resting)
    hrv[0] = min(hrv[0], duplicate, key=lambda record: record.key)
    async with sessions() as session:
        ids = {row.key: apple_raw_id(row) for row in await session.scalars(select(AppleRawRecord))}
    expected_ids = tuple(sorted(ids[record.key] for record in hrv))

    page, trace = await host_read(sessions, "hrv_ms")
    [row] = page["rows"]
    assert row["value"] == round((20 * 64 + int(hrv[0].body["value"])) / 65, 3)
    assert (row["definition"], row["method_version"]) == (
        "SDNN",
        "apple/hrv_ms/mean_distinct_timestamps/1",
    )
    assert row["evidence"] == {
        "ids": expected_ids[:64],
        "count": 65,
        "digest": health_evidence.digest("set", expected_ids),
        "complete": False,
    }
    assert trace.rows[0].evidence.ids == tuple(ids[record.key] for record in hrv)
    coverage, _ = await host_read(sessions, "hrv_ms", coverage=True)
    assert "rows" not in coverage and coverage["evidence"] == row["evidence"]
    assert coverage["selections"] == (
        {
            "selected": row["selected"],
            "definition": "SDNN",
            "method_version": row["method_version"],
            "unit": "ms",
            "days": 1,
        },
    )

    page, _ = await host_read(sessions, "resting_bpm")
    [row] = page["rows"]
    assert row["value"] == 61 and row["method_version"] == "apple/resting_bpm/last_sample/1"
    assert row["evidence"]["ids"] == (ids[resting[1].key],)


async def test_apple_version_ambiguity_uses_actual_projection_uuid(sessions):
    point = {"date": at(9).isoformat(), "source": "Synthetic monitor"}
    original = hae_metric("resting_heart_rate", "count/min", {**point, "qty": 49})
    corrected = hae_metric("resting_heart_rate", "count/min", {**point, "qty": 52})
    assert original.key == corrected.key and original.digest != corrected.digest
    await ingest(sessions, original)
    await ingest(sessions, corrected)
    page, _ = await host_read(sessions, "resting_bpm")
    async with sessions() as session:
        row_id = await session.scalar(select(RestingHeartRate.id))
    [row] = page["rows"]
    assert row["value"] == 52
    identifier = row["evidence"]["ids"][0]
    assert identifier.startswith(f"projection.apple.{RESTING}.{row_id}.")


async def test_garmin_published_scalar_uses_linked_input_and_exact_branch(sessions):
    async with sessions.begin() as session:
        source = f"resting-heart-rate:{DAY}"
        normalized = garmin_record_key("resting-heart-rate", str(DAY), "v2")
        bodies = {"daily-summaries": {"heartRate": {}}, "heart-rate": {"restingHeartRate": 56}}
        inputs = {
            kind: GarminRawRecord(
                kind=kind,
                key=str(DAY),
                body=body,
                body_sha256=payload_hash(body),
                first_seen_at=NOW,
            )
            for kind, body in bodies.items()
        }
        session.add_all(inputs.values())
        await session.flush()
        session.add_all(
            [
                GarminDailyProjection(
                    source_record_id=source,
                    normalized_key=normalized,
                    raw_record_ids={kind: row.id for kind, row in inputs.items()},
                ),
                RestingHeartRate(
                    provider=GARMIN,
                    google_data_point_id=normalized,
                    source_record_id=source,
                    timestamp=at(0),
                    bpm=56,
                ),
            ]
        )
        raw = inputs["heart-rate"]
        expected_id = f"raw.garmin.{raw.id}.{raw.body_sha256}"
    page, trace = await host_read(sessions, "resting_bpm")
    [row] = page["rows"]
    assert row["value"] == 56 and row["method_version"] == "garmin/resting_bpm/raw_backup/1"
    assert row["evidence"]["ids"] == (expected_id,)
    assert trace.rows[0].evidence.validation_branch == "heart-rate.restingHeartRate"


@pytest.mark.parametrize("case", ["heart", "empty", "other_day", "none", "zero", "unverified"])
async def test_captured_plugin_daily_binds_only_the_selected_observation(sessions, case):
    async def unused(*_):
        pytest.fail("a host read invoked a non-daily callback")

    windows = []
    binding = LegacySourceBinding("fixture.third", "SOFT_FIXTURE", "synthetic:", "FIXTURE")

    async def callback(_call, window):
        windows.append(window)
        if case == "empty":
            return []
        day = DAY - timedelta(days=1) if case == "other_day" else DAY
        value = None if case == "none" else 0.0
        return [DailyRead({day: {"resting_bpm": DailyValue(value, "FIXTURE", "SOFT_FIXTURE")}})]

    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders(
            "synthetic",
            heart_rate=unused,
            workouts=unused,
            daily=None if case == "heart" else callback,
        ),
        verified_daily=None
        if case == "unverified"
        else health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    snapshot = ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    if case == "unverified":
        with pytest.raises(ValueError, match="^read_context_unavailable$"):
            await host_read(sessions, "resting_bpm", snapshot=snapshot)
    else:
        page, _ = await host_read(sessions, "resting_bpm", snapshot=snapshot)
        [row] = page["rows"]
        if case == "zero":
            assert row["value"] == 0
            assert row["selected"]["origin"]["release_digest"] == "ae" * 32
            assert row["evidence"]["count"] == 1 and row["evidence"]["ids"][0].startswith("reader.")
        else:
            assert row["value"] is None and row["selected"] is None
    assert len(windows) == int(case != "heart")
    if windows:
        assert windows[0].metrics == ("resting_bpm",)
        assert (windows[0].start, windows[0].stop) == (at(0), at(0) + timedelta(days=1))


@pytest.mark.parametrize("count", [0, 31, 32])
async def test_host_window_bounds(sessions, count):
    kwargs = {
        "first": DAY,
        "until": DAY + timedelta(days=count),
        "cutoff": NOW + timedelta(days=32),
    }
    if count == 31:
        page, _ = await host_read(sessions, "resting_bpm", **kwargs)
        assert len(page["rows"]) == page["coverage"]["requested_days"] == 31
    else:
        with pytest.raises(ValueError, match="^invalid_window$"):
            await host_read(sessions, "resting_bpm", **kwargs)


@pytest.mark.parametrize(
    "metric,coverage,host_sha,receipt_sha",
    [
        (
            "hrv_ms",
            False,
            "dc09c38a0bf719d98d2a2a208e7e34b37bd9289e1aa5b70217b38409ad0db06f",
            "1601f016ba2944e5064b77db4e5560ed44b2cdf68cb4038118d9052beb6aa37f",
        ),
        (
            "hrv_ms",
            True,
            "02c75098073acfcceee351bb48c9cc890b4dc4c607c795cf0ecdefa88f321b10",
            "b0c635ed2e52027caf954c5adaf4c223b7f255071b1ce50e4eb8ba43f5b42679",
        ),
        (
            "sleep_sessions",
            False,
            "1c7142e4f1c92f3001171d1a9fd41666f15bf8d06cde42a6b9ec7e2f3cd18571",
            "032b2374c41cc894d9dd8b82fdc14f41d38f6760fc8bca376ee1b363483b45be",
        ),
        (
            "resting_bpm",
            False,
            "22bef37601f5b039fadbb0b9407396535365a859800bc7aa1bd63ef4ddc65183",
            "6d72852fb05e49b5d1720e927e520e8b4ad4113ddd096e417ef6d82ddb69ed72",
        ),
    ],
)
async def test_extraction_keeps_host_bytes_and_receipt_ids(
    monkeypatch, metric, coverage, host_sha, receipt_sha
):
    apple_ids = tuple(f"raw.apple.{i}.{'a' * 64}" for i in range(1, 66))
    sleep_id = f"raw.apple.66.{'b' * 64}"

    async def daily(*_):
        pytest.fail("the host bypassed tracing")

    async def traced_daily(_session, _window, _calendar, *, trace):
        trace.scalars[DAY, "hrv_ms", HEALTH_KIT] = InputEvidence(
            "apple/hrv_ms/mean_distinct_timestamps/1", apple_ids
        )
        trace.add_sleep(
            DAY,
            HEALTH_KIT,
            SleepInput(
                at(1),
                at(2),
                3600.0,
                ("from_normalized_columns",),
                InputEvidence("apple/sleep/stages/1", (sleep_id,)),
            ),
        )
        return (
            CoreDailyRead(
                {
                    DAY: {
                        "hrv_ms": DailyHrvValue(24.5, HEALTH_KIT, APPLE, hrv_definition="SDNN"),
                        "sleep_seconds": CoreDailyValue(3600.0, HEALTH_KIT, APPLE),
                    }
                }
            ),
        )

    async def callback(*_):
        pytest.fail("the host repeated a prefetched read")

    binding = LegacySourceBinding("fixture.third", "SOFT_FIXTURE", "synthetic:", "FIXTURE")
    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=callback),
        verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    prefetched = [
        (reader, DailyRead({DAY: {"resting_bpm": DailyValue(-0.0, "FIXTURE", "SOFT_FIXTURE")}}))
    ]
    archive = TracedArchiveReaders("apple", daily=daily, traced_daily=traced_daily)
    snapshot = ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    trace = HealthTrace()
    until = DAY + timedelta(days=2)
    reply = await read_host_health(
        None,
        request(metric, until=until, coverage=coverage),
        selection=ArchiveSelection((archive,), snapshot),
        policy=Policy(),
        trace=trace,
        plugin_reads=prefetched,
    )
    refs = count(1)
    monkeypatch.setattr(health, "token_hex", lambda _: f"{next(refs):032x}")
    invocation = health.Invocation(
        "fixture.consumer", 1, "fixture", "metric", (at(0), at(0) + timedelta(days=2))
    )
    ledger = health.ReceiptLedger(invocation)
    issued = _issue(ledger, reply, trace)
    receipt, index = ledger.lookup(issued.ref, invocation=invocation)
    first_ids = trace.rows[0].evidence.ids
    expected_ids = {
        "hrv_ms": apple_ids,
        "sleep_sessions": (sleep_id,),
        "resting_bpm": ("reader.ce0ca6098f7cf9c313c44aaff95ca2bd50ca86ca359e93e05827fcaff3a693e3",),
    }
    # Captured before moving the selection logic.
    assert hashlib.sha256(health_evidence.canonical_bytes(reply)).hexdigest() == host_sha
    assert hashlib.sha256(health.encode_health(issued)).hexdigest() == receipt_sha
    assert first_ids == expected_ids[metric]
    assert index is None
    assert receipt.evidence_ids == (
        (tuple(sorted(first_ids)),)
        if metric == "sleep_sessions"
        else (tuple(sorted(first_ids)), ())
    )

    if metric == "hrv_ms" and not coverage:

        async def relay(_session, _window, _calendar, *, trace):
            trace.scalars[DAY, "hrv_ms", HEALTH_KIT] = InputEvidence("synthetic/1", ())
            return (
                CoreDailyRead(
                    {
                        DAY: {
                            "hrv_ms": DailyHrvValue(
                                24.5, HEALTH_KIT, GOOGLE, hrv_definition="RMSSD"
                            )
                        }
                    }
                ),
            )

        google = TracedArchiveReaders("google", daily=daily, traced_daily=relay)
        zone = ZoneInfo("UTC")
        window = DashboardWindow(DAY, until, at(0), at(0) + timedelta(days=2))
        selected = await selection_read.selected_days(
            None,
            selection_read.SelectedReadRequest(
                window,
                CalendarRead(
                    until - timedelta(days=1), zone, DashboardSources(metrics=("hrv_ms",))
                ),
                Policy(),
                ArchiveSelection((archive, google), snapshot),
                trace=True,
                plugin_reads=prefetched,
            ),
        )
        winner, missing = selected.days
        assert winner.raw_selection.provider == winner.selected.provider == APPLE
        assert winner.definition == "SDNN" and winner.input_evidence.ids == apple_ids
        assert winner.evidence.count == 65 and winner.evidence.ids == tuple(sorted(apple_ids))[:64]
        assert winner.alternatives == (
            selection_read.SelectedAlternative(HEALTH_KIT, GOOGLE, 24.5, "RMSSD"),
        )
        assert missing.evidence.ids == () and missing.input_evidence is None


def test_selection_key_binds_policy_and_ordered_core():
    policy = Policy()
    archives = active_archives(settings())
    canonical = (
        b'["selection",1,[{"activity":["GARMIN","FITBIT","HEALTH_KIT"],'
        b'"health":["FITBIT","GARMIN","HEALTH_KIT"]},["google","garmin","fit","demo","apple"]]]'
    )
    key = selection_read.selection_key(policy, archives)
    assert key == hashlib.sha256(canonical).hexdigest()[:16]
    assert len(key) == 16 and key == key.lower()
    assert (
        len(
            {
                key,
                selection_read.selection_key(Policy(health=policy.health[::-1]), archives),
                selection_read.selection_key(Policy(activity=policy.activity[::-1]), archives),
                selection_read.selection_key(policy, archives[::-1]),
                selection_read.selection_key(policy, active_archives(settings(False))),
            }
        )
        == 5
    )


async def test_untraced_selection_keeps_packet_query_count(sqlite_sessions, monkeypatch):
    sessions = sqlite_sessions
    await store(sessions, "steps", steps("synthetic-packet", 120, at(8), at(9)))
    stop = at(0) + timedelta(days=2)
    window = DashboardWindow(DAY, stop.date(), at(0), stop)
    calendar = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources(metrics=("steps",)))
    selection = ArchiveSelection(active_archives(settings(False))[:1], CORE)
    policy = Policy()
    packets = []

    async def packed(session, first_hour, start, stop, keep):
        packets.append((first_hour, start, stop))
        for document in await session.scalars(select(RawHealthData.raw_json)):
            interval = document["steps"]["interval"]
            if keep(*(datetime.fromisoformat(interval[key]) for key in ("startTime", "endTime"))):
                yield document

    monkeypatch.setattr(google_step_packets, "packed_documents", packed)
    collect = AsyncMock(wraps=collect_days)
    monkeypatch.setattr(selection_read, "collect_days", collect)
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with sessions() as session:
            baseline = await collect_days(session, window, policy, selection, calendar=calendar)
            before = list(statements)
            statements.clear()
            result = await selection_read.selected_days(
                session, selection_read.SelectedReadRequest(window, calendar, policy, selection)
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    collect.assert_awaited_once()
    assert packets == [(at(0), at(0), stop)] * 2
    assert len(statements) == 1 and statements == before
    assert result.collected == baseline
    winner, missing = result.days
    assert (winner.date, winner.value, winner.selected.provider) == (DAY, 120, GOOGLE)
    assert (missing.date, missing.value) == (DAY + timedelta(days=1), None)
    assert all(day.evidence is day.input_evidence is None for day in result.days)


async def test_selected_day_google_source_alias_matches_across_trace_and_rank(sessions):
    platform = " Synthetic Mix "
    source = {"platform": platform}
    await store(sessions, RESTING, summary(RESTING, "alias", DAY, source, beatsPerMinute=47))
    start, end = at(1), at(2)
    await store(sessions, "sleep", sleep_record("alias", start, end, source))
    async with sessions.begin() as session:
        session.add(
            SleepSession(
                provider=DEMO,
                google_data_point_id="synthetic:alias",
                source_record_id="alias",
                duration_seconds=20,
                awake_seconds=0,
                start_time=start,
                end_time=start + timedelta(seconds=20),
            )
        )

    stop = at(0) + timedelta(days=1)
    window = DashboardWindow(DAY, stop.date(), at(0), stop)
    selection = ArchiveSelection(active_archives(settings(False)), CORE)
    expected = "OTHER." + health_evidence.digest("source", platform)[:16]
    async with sessions() as session:
        for traced in (False, True):
            daily = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources(metrics=("resting_bpm",)))
            [resting] = (
                await selection_read.selected_days(
                    session,
                    selection_read.SelectedReadRequest(
                        window, daily, Policy(), selection, trace=traced
                    ),
                )
            ).days
            assert resting.selected == health.Selection(expected, GOOGLE)
            daily = CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources(metrics=("sleep_seconds",)))
            for first in (platform.strip().upper(), DEMO):
                [day] = (
                    await selection_read.selected_days(
                        session,
                        selection_read.SelectedReadRequest(
                            window, daily, Policy(health=(first,)), selection, trace=traced
                        ),
                    )
                ).days
                assert day.selected.provider == (DEMO if first == DEMO else GOOGLE)
                [google] = [
                    cell for cell in (day.selected, *day.alternatives) if cell.provider == GOOGLE
                ]
                assert google.source == expected
