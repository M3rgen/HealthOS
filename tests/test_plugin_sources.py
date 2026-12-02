from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from support.plugin_adoption import ADAPTER
from support.plugin_adoption import BINDING as RETAINED
from test_plugin_adoption import LEGACY_RECORD
from test_plugin_adoption import adoption_database as adoption_database
from test_plugin_archive import capacity as capacity
from test_plugin_archive import raw_record, seed_plugins

from app.core.plugin_sdk import resolve_source_binding
from app.core.plugin_types import LegacySourceBinding, ProjectionOutput, ReadWindow
from app.core.plugin_validation import PluginValidationError
from app.models import health
from app.models.plugin_archive import PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.services.archive.plugin_adoption import adopt_legacy_archive
from app.services.archive.plugin_payloads import PluginArchiveError
from app.services.archive.plugin_records import PluginArchive
from app.services.providers.plugin_projection import TARGETS
from app.services.providers.plugin_sources import (
    LegacyProjectionIdentity,
    PluginProjectionWriter,
    normalized_key,
)

PLUGIN = "aaaaaaaaaaaaaaaa.bbbbbbbbbbbbbbbb"  # 40-character provider.
NOW = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
SPAN = {"start_time": NOW, "end_time": NOW + timedelta(hours=2)}
MEASUREMENTS = {
    "steps": ({**SPAN, "value": 123, "unit": "count"}, {"count": 123}),
    "distance": ({**SPAN, "value": 14.2, "unit": "m"}, {"meters": Decimal("14.2")}),
    "energy_expenditure": ({**SPAN, "value": 51, "unit": "kcal"}, {"kcal": 51}),
    "heart_rate": ({"value": 72.12345, "unit": "bpm"}, {"bpm": Decimal("72.123")}),
    "resting_heart_rate": ({"value": 59, "unit": "bpm"}, {"bpm": 59}),
    "heart_rate_variability": (
        {"metrics": {"sdnn_ms": 23}},
        {"metrics": {"sdnn_ms": 23}, "rmssd": None},
    ),
    "oxygen_saturation": ({"value": 98, "unit": "percent"}, {"spo2": 98}),
    "respiratory_rate": (
        {"value": 16, "unit": "breaths/min", "metric_type": "sleep"},
        {"breaths_per_minute": 16, "metric_type": "sleep"},
    ),
    "vo2_max": (
        {"value": 53, "unit": "ml/kg/min"},
        {"ml_per_kg_min": 53, "metric_type": "vo2_max"},
    ),
    "weight": ({"value": 72, "unit": "kg"}, {"kilograms": 72}),
    "temperature": (
        {"value": 33, "unit": "degC", "metric_type": "wrist"},
        {"celsius": 33, "metric_type": "wrist"},
    ),
    "sleep_sessions": (
        {**SPAN, "stage": "night", "light_sleep_seconds": 1200},
        {"duration_seconds": None, "light_sleep_seconds": 1200},
    ),
    "exercise_sessions": (
        {
            **SPAN,
            "exercise_type": "hiking",
            "duration_seconds": 7100,
            "metrics": {"max": 200},
            "scalar_summary": {"a": 3},
            "activity_summary": {"b": 4},
        },
        {"exercise_type": "hiking", "duration_seconds": 7100, "calories_kcal": None},
    ),
    "scalar_metrics": (
        {"metric_type": "stand", "unit": None, "value": None, "attributes": {"value": "stood"}},
        {"data_type": "stand", "attributes": {"value": "stood"}, "value": None, "unit": None},
    ),
}
HEART = {"start_time": NOW, "value": 71, "unit": "bpm"}


def make_archive(sessions, capacity, writer, *, legacy=None):
    return PluginArchive(
        sessions,
        writer.binding,
        capacity(),
        legacy=legacy,
        context=writer.archive_context(sessions),
    )


async def exercise_targets(sessions, capacity):
    await seed_plugins(sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    async with archive.batch() as batch:
        [receipt] = await batch.append_records(
            [dict(raw_record(), source_name="Synthetic Watch", source_timezone="+02:00")]
        )
        for kind, (values, _) in MEASUREMENTS.items():
            await batch.project(
                kind, {"start_time": NOW, **values}, key="one", record_id=receipt.id
            )
        await batch.project("heart_rate", HEART, key="two", record_id=receipt.id)
    for kind in MEASUREMENTS:
        rows = await archive.query(kind, window=ReadWindow(NOW, NOW + timedelta(days=1)))
        assert {r["record_id"] for r in rows} == {receipt.id}, kind
        assert all(r["values"]["start_time"] == NOW.isoformat() for r in rows)
    hrv_window = ReadWindow(NOW, NOW + timedelta(days=1), metrics=("hrv_ms",))
    assert await archive.query("heart_rate_variability", window=hrv_window) == []
    [sdnn] = await archive.query(
        "heart_rate_variability", window=replace(hrv_window, metrics=("sdnn_ms",))
    )
    assert sdnn["values"]["metrics"] == {"sdnn_ms": 23}
    inside = ReadWindow(NOW + timedelta(minutes=20), NOW + timedelta(minutes=30))
    assert len(await archive.query("sleep_sessions", window=inside)) == 1
    assert await archive.daily("sleep_sessions", window=inside) == []
    async with sessions() as session:
        assert set(TARGETS) == set(MEASUREMENTS)
        for kind, (_, expected) in MEASUREMENTS.items():
            model, _ = TARGETS[kind]
            identity = writer.binding.key_prefix + "one"
            row = (
                await session.scalars(select(model).where(model.google_data_point_id == identity))
            ).one()
            assert all(getattr(row, column) == value for column, value in expected.items()), kind
            assert (row.provider, row.source_record_id, row.device, row.source_timezone) == (
                writer.binding.provider,
                receipt.id,
                "Synthetic Watch",
                "+02:00",
            )
            meta = await session.get(PluginProjectionOutput, (kind, identity))
            assert (
                meta.row_id,
                meta.record_id,
                meta.source_code,
                meta.channel,
                meta.raw_kind,
                meta.source_key,
            ) == (row.id, receipt.id, PLUGIN, "default", "quantity", "a")
            if kind == "exercise_sessions":
                assert meta.extra_fields == {
                    "metrics": {"max": 200},
                    "scalar_summary": {"a": 3},
                    "activity_summary": {"b": 4},
                }
            elif kind == "sleep_sessions":
                assert meta.extra_fields == {"stage": "night"}
        assert await session.scalar(select(func.count()).select_from(PluginProjectionOutput)) == 15
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1


async def test_all_targets_and_record_fanout(sessions, capacity):
    await exercise_targets(sessions, capacity)


async def exercise_revision(sessions, capacity):
    await seed_plugins(sessions, PLUGIN, "other.plugin")
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    other = make_archive(sessions, capacity, PluginProjectionWriter("other.plugin"))
    async with sessions.begin() as session:
        session.add(
            health.HeartRate(google_data_point_id="google/alternative", timestamp=NOW, bpm=74)
        )
    async with archive.batch() as batch:
        [v1] = await batch.append_records([raw_record(body={"v": 1})])
        await batch.project("heart_rate", HEART, record_id=v1.id, key="same")
    identity = writer.binding.key_prefix + "same"
    async with sessions.begin() as session:
        original = (
            await session.scalars(
                select(health.HeartRate).where(health.HeartRate.google_data_point_id == identity)
            )
        ).one()
        row_id = original.id
        original.is_quarantined = True
        original.quarantine_reason = "owner review"
    async with archive.batch() as batch:
        [v2] = await batch.append_records([raw_record(body={"v": 2})])
        await batch.project("heart_rate", {**HEART, "value": 92}, record_id=v2.id, key="same")
    # Choose a timestamp distinct from the database's current clock. A repeated
    # UPDATE, even with identical data, would advance it via the ORM onupdate.
    marker = datetime(2005, 1, 1, tzinfo=UTC)
    async with sessions.begin() as session:
        row = await session.get(health.HeartRate, row_id)
        row.updated_at = marker
    async with archive.batch() as batch:
        await batch.project("heart_rate", HEART, record_id=v1.id, key="same")
        await batch.project("heart_rate", {**HEART, "value": 92}, record_id=v2.id, key="same")
        await batch.project("heart_rate", HEART, record_id=v1.id, key="old-only")
    [different] = await archive.append_records([raw_record("unrelated")])
    [foreign] = await other.append_records([raw_record()])
    for bad, code in [
        (different.id, "projection_key_conflict"),
        (foreign.id, "archive_record_unknown"),
        ("unknown", "archive_record_unknown"),
    ]:
        with pytest.raises(PluginArchiveError, match=code):
            async with archive.batch() as batch:
                await batch.project("heart_rate", HEART, record_id=bad, key="same")
    async with other.batch() as batch:
        await batch.project("heart_rate", HEART, record_id=foreign.id, key="same")
    async with sessions() as session:
        row = await session.get(health.HeartRate, row_id)
        assert row.updated_at.replace(tzinfo=row.updated_at.tzinfo or UTC) == marker
        assert (row.bpm, row.is_quarantined, row.quarantine_reason, row.source_record_id) == (
            92,
            True,
            "owner review",
            v2.id,
        )
        google = (
            await session.scalars(
                select(health.HeartRate).where(health.HeartRate.provider == "GOOGLE")
            )
        ).one()
        assert google.bpm == 74 and google.source_record_id is None
        assert await session.scalar(select(func.count()).select_from(health.HeartRate)) == 3
        assert await session.scalar(select(func.count()).select_from(PluginProjectionOutput)) == 2
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 4


async def test_versions_and_alternatives(sessions, capacity):
    await exercise_revision(sessions, capacity)


async def exercise_occupied_key(sessions, capacity):
    await seed_plugins(sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    [version] = await archive.append_records([raw_record()])
    async with sessions.begin() as session:
        session.add(
            health.HeartRate(
                google_data_point_id=writer.binding.key_prefix + "occupied", timestamp=NOW, bpm=88
            )
        )
    with pytest.raises(PluginArchiveError, match="projection_key_conflict"):
        async with archive.batch() as batch:
            await batch.project("heart_rate", HEART, record_id=version.id, key="occupied")
    async with archive.batch() as batch:
        await batch.project("heart_rate", HEART, record_id=version.id, key="own")
    async with sessions.begin() as session:
        row = (
            await session.scalars(
                select(health.HeartRate).where(health.HeartRate.provider == writer.binding.provider)
            )
        ).one()
        row.source_record_id = "unrelated"
    with pytest.raises(PluginArchiveError, match="projection_key_conflict"):
        async with archive.batch() as batch:
            await batch.project("heart_rate", HEART, record_id=version.id, key="own")
    with pytest.raises(PluginValidationError, match="projection_unit"):
        async with archive.batch() as batch:
            await batch.project(
                "heart_rate", {**HEART, "unit": "invalid"}, record_id=version.id, key="own"
            )
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1
        assert (
            await session.scalar(
                select(health.HeartRate.bpm).where(health.HeartRate.provider == "GOOGLE")
            )
            == 88
        )


async def test_collision_checks_provider_and_raw_provenance(sessions, capacity):
    await exercise_occupied_key(sessions, capacity)


def test_core_reserves_the_apple_provider_and_key_prefix():
    from app.plugin_context import LEGACY_BINDINGS

    binding = LegacySourceBinding(PLUGIN, "APPLE", "apple:", "HEALTH_KIT")
    assert "apple" not in LEGACY_BINDINGS
    with pytest.raises(PluginValidationError, match="unapproved_legacy_binding"):
        PluginProjectionWriter(binding.plugin_id, legacy_alias="apple", approved=LEGACY_BINDINGS)
    for claimed in (replace(binding, key_prefix="retained:"), replace(binding, provider="DIRECT")):
        with pytest.raises(PluginArchiveError, match="projection_binding"):
            PluginProjectionWriter(
                binding.plugin_id, legacy_alias="apple", approved={"apple": claimed}
            )


def test_alias_and_long_keys():
    with pytest.raises(PluginValidationError, match="unapproved"):
        PluginProjectionWriter(PLUGIN, legacy_alias="retained", approved={"retained": RETAINED})
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        PluginProjectionWriter(
            PLUGIN,
            legacy_alias="google",
            approved={"google": replace(RETAINED, plugin_id=PLUGIN, provider="GOOGLE")},
        )
    binding = resolve_source_binding(PLUGIN)
    assert len(binding.provider) == 40
    digest = normalized_key(binding, "🙂" * 512)
    assert digest.startswith(binding.key_prefix) and len(digest) <= 512
    assert digest != normalized_key(binding, digest.removeprefix(binding.key_prefix))


async def test_host_verified_legacy_labels(adoption_database, capacity):
    historical, _, sessions = adoption_database
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, RETAINED, ADAPTER if historical else None)
        if historical:
            session.add(
                health.HeartRate(
                    google_data_point_id="retained:same",
                    provider="RETAINED",
                    source_record_id="delivery:same",
                    timestamp=NOW,
                    bpm=65,
                )
            )

    def labels(raw, output):
        return LegacyProjectionIdentity(raw["key"], raw["channel"] + ":" + raw["key"], "+01:00")

    writer = PluginProjectionWriter(
        RETAINED.plugin_id,
        legacy_alias="old",
        approved={"old": RETAINED},
        legacy=legacy,
        legacy_identity=labels,
    )
    archive = make_archive(sessions, capacity, writer, legacy=legacy)
    async with archive.batch() as batch:
        [new] = await batch.append_records(
            [{**LEGACY_RECORD, "channel": "delivery", "body": {"v": 2}}]
        )
        await batch.project("heart_rate", HEART, record_id=new.id, key="same")
    async with sessions() as session:
        row = (await session.scalars(select(health.HeartRate))).one()
        assert (row.provider, row.google_data_point_id, row.source_record_id, row.bpm) == (
            "RETAINED",
            "retained:same",
            "delivery:same",
            71,
        )
        meta = await session.get(PluginProjectionOutput, ("heart_rate", "retained:same"))
        assert meta.record_id == new.id
    with pytest.raises(PluginArchiveError, match="projection_legacy_identity"):
        async with archive.batch() as batch:
            await batch.project("heart_rate", HEART, record_id=new.id, key="alien")
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        async with sessions.begin() as session:
            await writer(
                session,
                resolve_source_binding(PLUGIN),
                ProjectionOutput("heart_rate", "same", new.id, HEART),
            )


async def exercise_scalar_reclassification(sessions, capacity):
    await seed_plugins(sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    first_values = {"start_time": NOW, "metric_type": "metric.a", "value": 3, "unit": "mg"}
    second_values = {
        **first_values,
        "metric_type": "metric.b",
        "value": None,
        "unit": None,
        "attributes": {"value": "label"},
    }
    async with archive.batch() as batch:
        [first] = await batch.append_records([raw_record(body={"v": 1})])
        await batch.project("scalar_metrics", first_values, record_id=first.id, key="stable")
        [second] = await batch.append_records([raw_record(body={"v": 2})])
        await batch.project("scalar_metrics", second_values, record_id=second.id, key="stable")
    async with sessions() as session:
        scalar = (await session.scalars(select(health.ScalarMetric))).one()
        assert (
            scalar.data_type,
            scalar.value,
            scalar.unit,
            scalar.attributes,
            scalar.source_record_id,
        ) == ("metric.b", None, None, {"value": "label"}, second.id)


async def test_scalar_reclassification(sessions, capacity):
    await exercise_scalar_reclassification(sessions, capacity)


async def test_historical_row_with_unverified_source_is_preserved(adoption_database, capacity):
    historical, _, sessions = adoption_database
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, RETAINED, ADAPTER if historical else None)
        session.add(
            health.HeartRate(
                google_data_point_id="retained:same",
                provider=RETAINED.provider,
                source_record_id="other:raw",
                timestamp=NOW,
                bpm=64,
            )
        )

    def labels(raw, output):
        return LegacyProjectionIdentity(raw["key"], raw["channel"] + ":" + raw["key"])

    writer = PluginProjectionWriter(
        RETAINED.plugin_id,
        legacy_alias="old",
        approved={"old": RETAINED},
        legacy=legacy,
        legacy_identity=labels,
    )
    archive = make_archive(sessions, capacity, writer, legacy=legacy)
    [record] = await archive.append_records([{**LEGACY_RECORD, "channel": "delivery"}])
    with pytest.raises(PluginArchiveError, match="projection_key_conflict"):
        async with archive.batch() as batch:
            await batch.project("heart_rate", HEART, record_id=record.id, key="same")
    async with sessions() as session:
        row = (await session.scalars(select(health.HeartRate))).one()
        assert (row.bpm, row.source_record_id) == (64, "other:raw")
        assert await session.scalar(select(func.count()).select_from(PluginProjectionOutput)) == 0


@pytest.mark.parametrize("identity", ["provider", "source_code", "key_prefix"])
def test_host_legacy_namespaces_have_one_owner(identity):
    other = replace(
        RETAINED,
        plugin_id="another.fixture",
        provider="OTHER",
        source_code="OTHER",
        key_prefix="other:",
    )
    collision = replace(other, **{identity: getattr(RETAINED, identity)})
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        PluginProjectionWriter(
            RETAINED.plugin_id,
            legacy_alias="legacy",
            approved={"legacy": RETAINED, "conflict": collision},
        )


async def exercise_current_reads(sessions, capacity):
    await seed_plugins(sessions, PLUGIN, "other.plugin")
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    window = ReadWindow(
        NOW - timedelta(hours=1), NOW + timedelta(hours=5), timezone="Europe/Brussels"
    )
    measure = {**SPAN, "value": 12, "unit": "count"}
    async with archive.batch() as batch:
        [v1] = await batch.append_records([raw_record(body={"v": 1})])
        await batch.project("steps", measure, record_id=v1.id, key="A")
        await batch.project("steps", measure, record_id=v1.id, key="B")
    assert [r["key"] for r in await archive.query("steps", window=window)] == ["A", "B"]
    assert len(await archive.query("steps", window=window, limit=1)) == 1
    [daily] = await archive.daily("steps", window=window)
    assert daily.days[NOW.date()]["steps"].value == 24
    async with archive.batch() as batch:
        [v2] = await batch.append_records([raw_record(body={"v": 2})])
        await batch.project("steps", {**measure, "value": 19}, record_id=v2.id, key="A")
        # Identical raw keys in a distinct raw kind have independent version histories.
        [other_kind] = await batch.append_records([{**raw_record(), "kind": "other"}])
        await batch.project("steps", measure, record_id=other_kind.id, key="C")
    [a, c] = await archive.query("steps", window=window)
    assert (a["key"], a["record_id"], a["provider"], a["source"], a["values"]["value"]) == (
        "A",
        v2.id,
        writer.binding.provider,
        PLUGIN,
        19,
    )
    assert (c["key"], c["record_id"]) == ("C", other_kind.id)
    [daily] = await archive.daily("steps", window=window)
    assert daily.days[NOW.date()]["steps"].value == 31
    [unsupported] = await archive.append_records([raw_record(body={"v": 3})])
    assert unsupported.id != v2.id
    assert [r["key"] for r in await archive.query("steps", window=window)] == ["C"]
    [daily] = await archive.daily("steps", window=window)
    assert daily.days[NOW.date()]["steps"].value == 12
    other = make_archive(sessions, capacity, PluginProjectionWriter("other.plugin"))
    assert await other.query("steps", window=window) == []
    assert await archive.daily("steps", window=replace(window, sources=("other.plugin",))) == []
    assert await archive.query("steps", window=replace(window, metrics=("weight",))) == []
    with pytest.raises(PluginArchiveError, match="archive_query_window"):
        await archive.query("steps", window=replace(window, stop=window.start))
    with pytest.raises(PluginArchiveError, match="archive_query_window"):
        await archive.daily("steps", window=replace(window, stop=window.start + timedelta(days=92)))
    async with sessions.begin() as session:
        kept = (
            await session.scalars(
                select(health.Steps).where(health.Steps.source_record_id == other_kind.id)
            )
        ).one()
        kept.is_quarantined = True
    assert await archive.query("steps", window=window) == []
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 4
        assert await session.scalar(select(func.count()).select_from(PluginProjectionOutput)) == 3


async def test_archive_serves_only_current_projections(sessions, capacity):
    await exercise_current_reads(sessions, capacity)


async def exercise_retained_reads(sessions, capacity):
    from sqlalchemy import JSON, Uuid, literal
    from support.plugin_adoption import RECORD, STAMP, receipt

    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, RETAINED, ADAPTER)
        old = health.HeartRate(
            google_data_point_id="retained:same",
            provider=RETAINED.provider,
            source_record_id="delivery:same",
            timestamp=STAMP,
            bpm=60,
        )
        session.add(old)
        await session.flush()
        row_id = old.id
    record_id = receipt(RECORD, 1)
    retained = select(
        literal("heart_rate").label("kind"),
        literal(row_id, type_=Uuid).label("row_id"),
        literal("retained:same").label("normalized_key"),
        literal("same").label("output_key"),
        literal(record_id).label("record_id"),
        literal("delivery:same").label("source_record_id"),
        literal({}, type_=JSON).label("extra_fields"),
    ).subquery()
    writer = PluginProjectionWriter(
        RETAINED.plugin_id,
        legacy_alias="old",
        approved={"old": RETAINED},
        legacy=legacy,
        legacy_identity=lambda raw, _: LegacyProjectionIdentity(
            raw["key"], "delivery:" + raw["key"]
        ),
    )
    archive = PluginArchive(
        sessions,
        writer.binding,
        capacity(),
        legacy=legacy,
        context=writer.archive_context(sessions, retained_outputs=retained),
    )
    window = ReadWindow(STAMP, STAMP + timedelta(days=1))
    [before] = await archive.query("heart_rate", window=window)
    assert (before["record_id"], before["values"]["value"]) == (record_id, 60)
    async with archive.batch() as batch:
        await batch.project(
            "heart_rate",
            {"start_time": STAMP, "value": 65, "unit": "bpm"},
            record_id=record_id,
            key="same",
        )
    assert [r["values"]["value"] for r in await archive.query("heart_rate", window=window)] == [65]
    [v2] = await archive.append_records(
        [{**LEGACY_RECORD, "channel": "delivery", "body": {"v": 2}}]
    )
    assert await archive.query("heart_rate", window=window) == []
    async with archive.batch() as batch:
        await batch.project(
            "heart_rate",
            {"start_time": STAMP, "value": 68, "unit": "bpm"},
            record_id=v2.id,
            key="same",
        )
    [after] = await archive.query("heart_rate", window=window)
    assert (after["id"], after["record_id"], after["values"]["value"]) == (str(row_id), v2.id, 68)


@pytest.mark.parametrize("adoption_database", [True], indirect=True, ids=["upgraded"])
async def test_retained_normalized_rows_merge_once_and_latest_wins(adoption_database, capacity):
    historical, _, sessions = adoption_database
    assert historical
    await exercise_retained_reads(sessions, capacity)


async def test_daily_dst_alternatives_and_read_budgets(sessions, capacity, monkeypatch):
    from app.services.providers import plugin_projection_reading as reading

    await seed_plugins(sessions, PLUGIN)
    writer = PluginProjectionWriter(PLUGIN)
    archive = make_archive(sessions, capacity, writer)
    # One hour before local midnight and the complete 25-hour autumn civil day.
    start, stop = NOW - timedelta(hours=3, minutes=30), NOW + timedelta(hours=22, minutes=30)
    values = {"start_time": start, "end_time": stop, "value": 260, "unit": "count"}
    async with archive.batch() as batch:
        for channel in ("export", "relay"):
            [version] = await batch.append_records(
                [dict(raw_record(), channel=channel, source_name="Watch")]
            )
            await batch.project("steps", values, record_id=version.id, key=channel)
    window = ReadWindow(start, stop, "Europe/Brussels")
    reads = await archive.daily("steps", window=window)
    assert len(reads) == 2
    for read in reads:
        assert [day["steps"].value for day in read.days.values()] == [10, 250]
    monkeypatch.setattr(
        reading, "DEFAULT_BUDGETS", replace(reading.DEFAULT_BUDGETS, metric_records=1)
    )
    with pytest.raises(PluginArchiveError, match="archive_query_limit"):
        await archive.daily("steps", window=window)
    monkeypatch.setattr(
        reading, "DEFAULT_BUDGETS", replace(reading.DEFAULT_BUDGETS, metric_input_bytes=32)
    )
    with pytest.raises(PluginArchiveError, match="archive_query_bytes"):
        await archive.query("steps", window=window, limit=1)
