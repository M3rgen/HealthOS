"""Apple projection sets follow revisions while retaining raw evidence and quarantine."""

import pytest
from apple_fixtures import hae_body, hae_metric
from apple_norm_records import activity_summary
from sqlalchemy import select
from support import pg_backend
from test_apple_readers import BAND, DAY, ZONE, at

from app.apple.hae import parse_hae
from app.apple.records import body_digest
from app.models.apple import AppleRawRecord
from app.models.health import ScalarMetric, Steps
from app.services.providers import apple_archive, apple_readers
from app.services.providers.apple_normalize import normalize_archive, normalize_records
from app.services.providers.apple_receiver import receive_hae
from app.services.readers import daily_window


def _steps_payload(value):
    point = {"date": at(8).isoformat(), "qty": value, "source": BAND}
    return hae_body(metrics=[hae_metric("step_count", "count", point)])


async def _daily_steps(sessions):
    async with sessions() as session:
        days, _ = await apple_readers.daily_values(
            session, daily_window(DAY, 1, ZONE), ZONE, ("steps",)
        )
    return days


@pytest.mark.parametrize("number_text,zero", [(b"1e-1000", 0.0), (b"-1e-1000", -0.0)])
async def test_binary64_underflow_number_arrives_as_zero_hae(sessions, number_text, zero):
    """A JSON number below binary64 range is archived as zero (a documented limit)."""
    measurements = (
        ("step_count", "count", 0),
        ("resting_heart_rate", "count/min", 8),
        ("heart_rate_variability", "ms", 8),
        ("blood_oxygen_saturation", "%", 8),
    )
    body = hae_body(
        metrics=[
            hae_metric(
                name, unit, {"date": at(hour).isoformat(), "qty": "underflow", "source": BAND}
            )
            for name, unit, hour in measurements
        ]
    ).replace(b'"underflow"', number_text)
    assert await receive_hae(sessions, body, {"Automation-Aggregation": "days"}) == "ok"
    async with sessions() as session:
        rows = (await session.scalars(select(AppleRawRecord))).all()
        assert sorted(row.type for row in rows) == sorted(name for name, _, _ in measurements)
        for row in rows:
            point = row.body["point"]
            # jsonb canonicalizes signed zero after the receiver hashes the raw record.
            archived = 0.0 if pg_backend.BACKEND == "postgres" else zero
            assert repr(point["qty"]) == repr(archived)
            assert row.body_sha256 == body_digest({**row.body, "point": {**point, "qty": zero}})
        window = daily_window(DAY, 1, ZONE)
        metrics = ("steps", "resting_bpm", "hrv_ms", "spo2")
        days, _ = await apple_readers.daily_values(session, window, ZONE, metrics)
        assert days == {DAY: {"steps": 0}}


@pytest.mark.parametrize("incremental", [True, False], ids=["receiver", "clean-replay"])
async def test_rejected_step_revision_has_the_same_visibility_after_delivery_and_replay(
    sessions, incremental
):
    first, correction = _steps_payload(500), _steps_payload("1e100")
    if incremental:
        assert await receive_hae(sessions, first, {}) == "ok"
        assert await _daily_steps(sessions) == {DAY: {"steps": 500}}
        assert await receive_hae(sessions, correction, {}) == "ok"
        assert await receive_hae(sessions, correction, {}) == "duplicate"
        assert await receive_hae(sessions, first, {}) == "duplicate"
        assert await _daily_steps(sessions) == {}
    else:
        async with sessions.begin() as session:
            await apple_archive.write_records(
                session, [*parse_hae(first).records, *parse_hae(correction).records]
            )
    async with sessions.begin() as session:
        stats = await normalize_archive(session, batch=1)
        assert (stats.inserted, stats.updated, stats.skipped) == (0, 0, 1)
        raws = (await session.scalars(select(AppleRawRecord).order_by(AppleRawRecord.id))).all()
        assert [raw.body["point"]["qty"] for raw in raws] == [500, "1e100"]
        assert raws[0].key == raws[1].key and raws[0].body_sha256 != raws[1].body_sha256
        assert not (await session.scalars(select(Steps))).all()
    assert await _daily_steps(sessions) == {}


@pytest.mark.parametrize("channel", ["export", "hae"])
async def test_revised_multipart_record_removes_a_part_that_disappeared(sessions, channel):
    def version(**parts):
        if channel == "export":
            return activity_summary(
                DAY.isoformat(), **{name: str(value) for name, value in parts.items()}
            )
        point = {"date": at(8).isoformat(), "source": BAND, **parts}
        payload = hae_body(metrics=[hae_metric("fixture_multi_part", "test", point)])
        return parse_hae(payload).records[0]

    first, correction = version(alpha=17, beta=23), version(beta=29)
    assert first.key == correction.key
    async with sessions.begin() as session:
        new = await apple_archive.write_records(session, [first])
        assert (await normalize_records(session, new)).inserted == 2
    async with sessions.begin() as session:
        new = await apple_archive.write_records(session, [correction])
        assert (await normalize_records(session, new)).updated == 1
        assert (await normalize_archive(session)).unchanged == 1
    async with sessions() as session:
        (row,) = (await session.scalars(select(ScalarMetric))).all()
        assert row.data_type.endswith(":beta") and row.value == 29
        assert (
            await session.scalars(select(AppleRawRecord.body).order_by(AppleRawRecord.id))
        ).all() == [first.body, correction.body]


async def test_manual_quarantine_survives_a_rejected_and_then_a_valid_revision(sessions):
    assert await receive_hae(sessions, _steps_payload(500), {}) == "ok"
    async with sessions.begin() as session:
        original = (await session.scalars(select(Steps))).one()
        original_id = original.id
        original.is_quarantined = True
        original.quarantine_reason = "Fixture owner exclusion"
    for value, stored in (("1e100", 500), (700, 700)):
        assert await receive_hae(sessions, _steps_payload(value), {}) == "ok"
        assert await _daily_steps(sessions) == {}
        async with sessions.begin() as session:
            await normalize_archive(session)
            current = (await session.scalars(select(Steps))).one()
            assert (current.id, current.count) == (original_id, stored)
            assert current.is_quarantined and current.quarantine_reason == "Fixture owner exclusion"
