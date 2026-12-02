"""Host daily selection and optional evidence leave the legacy dashboard intact."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from apple_norm_records import hae_metric, quantity, sleep
from derived_records import store, summary
from identity_records import fitbit, phone
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_apple_readers import ingest

from app.core import plugin_health_contract as health
from app.core.config import Settings
from app.core.normalization import payload_hash
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.providers import APPLE, GARMIN, GOOGLE, HEALTH_KIT, garmin_record_key
from app.db.base import Base
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import HeartRateVariability, RestingHeartRate
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.plugin_health_context import _issue
from app.services.dashboard_views import dashboard_data
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection, ReadSnapshot
from app.services.dashboard_views.host_health_read import HealthTrace, read_host_health
from app.services.identities import Policy
from app.services.providers import active_archives
from app.services.readers import BoundReader, DashboardQuery, PluginReaders, health_evidence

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
    digest = hashlib.sha256(json.dumps(dashboard, default=str).encode()).hexdigest()
    sql_digest = hashlib.sha256("\n".join(sorted(statements)).encode()).hexdigest()
    # Measured on 1934a90d. Sort SQL because Apple has three independent scalar
    # queries whose order depends on Python's hash seed. The SQL text fixes the
    # exact selected columns without requiring the driver to expose result metadata.
    assert len(statements) == 33
    assert digest == "8662976ad8d7d07a62d370289f768edf88ef8cb48317c78e496b3ef024230f47"
    # 20261128_0051: the daily summary candidates are ordered by their last sighting only on
    # days with rival candidates (raw_health_data_seen); with the old ORDER BY
    # (source_start_time, last_seen_at) the statements hash to e223793c… as before.
    assert sql_digest == "159c34bdbff26f873c1f64c76e36b9e2603d4dd2e0dce5d1a709f261fe3a5c49"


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


async def host_read(sessions, metric, *, apple=True, policy=None, snapshot=CORE, **kwargs):
    state = HealthTrace()
    async with sessions.begin() as session, database(session).readonly(session):
        reply = await read_host_health(
            session,
            request(metric, **kwargs),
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


async def test_missing_days_and_zero_at_cutoff_have_distinct_coverage(sessions):
    today = DAY + timedelta(days=2)
    await store(sessions, RESTING, summary(RESTING, "zero", today, beatsPerMinute=0))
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
        "today_with_value": True,
        "missing_days": ((DAY).isoformat(), (DAY + timedelta(days=1)).isoformat()),
    }
    first, second, zero = page["rows"]
    for row in (first, second):
        assert row["value"] is row["selected"] is row["method_version"] is row["definition"] is None
        assert row["missing_reason"] == "no_selected_measurement"
        assert row["evidence"] == health_evidence.evidence_summary(())
    assert zero["value"] == 0 and zero["missing_reason"] is None
    assert zero["unit"] == "bpm" and zero["definition"] == "resting_heart_rate"
    assert zero["method_version"] == "google/resting_bpm/beatsPerMinute/1"
    assert trace.rows[-1].row == zero and len(trace.rows[-1].evidence.ids) == 1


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
    assert (
        row["value"] == 56 and row["method_version"] == "garmin/resting_bpm/published_normalized/1"
    )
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
