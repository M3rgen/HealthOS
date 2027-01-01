"""Normalized coverage exclusions against the original outer join and eligibility rule."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import and_, case, literal, or_, select
from sqlalchemy.orm import aliased
from support.coverage_fixtures import PATH, QUERY, SEEN, raw
from support.coverage_fixtures import api as api
from support.coverage_fixtures import archive as archive

from app.core.providers import GARMIN, GOOGLE
from app.models.eligibility import normalized_counted
from app.models.health import SleepSession, Steps, Weight
from app.models.identity_tables import RawHealthDataSupersession, RawSourceDevice
from app.models.state import RawHealthData
from app.services.synchronization import coverage_reading, retrieval_coverage
from app.services.synchronization.coverage_types import Window

DAY = date(2026, 9, 1)
WINDOW = Window(DAY, DAY, SEEN.date(), ZoneInfo("UTC"))
START, STOP = WINDOW.start, WINDOW.stop
HOUR = timedelta(hours=1)
KINDS = ("steps", "sleep", "weight")
KEYS = ("quarantined", "without_raw_record", "source_deleted", "superseded")


def normalized(kind, key, start=START, end=START + HOUR, **flags):
    flags["google_data_point_id"] = key
    if kind == "weight":
        return Weight(timestamp=start, kilograms=70, **flags)
    if kind == "sleep":
        return SleepSession(start_time=start, end_time=end, **flags)
    return Steps(start_time=start, end_time=end, count=100, **flags)


async def reference(session, metric, window):
    """Keep the original SQL decision, then tally the small synthetic result in Python."""
    model = coverage_reading.NORMALIZED[metric.read]
    source = aliased(RawHealthData)
    missing = source.id.is_(None)
    if metric.read == "steps":
        left = case((missing, model.start_time), else_=source.source_start_time)
        right = case((missing, model.end_time), else_=source.source_end_time)
        bounds = (right > window.start, left < window.stop)
    else:
        when = (
            case((missing, model.end_time), else_=source.source_end_time)
            if metric.read == "sleep"
            else case((missing, model.timestamp), else_=source.source_start_time)
        )
        bounds = (when >= window.start, when < window.stop)
    rows = await session.execute(
        select(
            or_(model.is_quarantined.is_(True), source.is_quarantined.is_(True)),
            missing,
            source.source_deleted_at.is_not(None),
        )
        .select_from(model)
        .outerjoin(
            source,
            and_(
                source.data_type == metric.data_type,
                source.google_data_point_id == model.google_data_point_id,
            ),
        )
        .where(model.provider == GOOGLE, *bounds, ~normalized_counted(model, (metric.data_type,)))
    )
    counts = dict.fromkeys(KEYS, 0)
    for flags in rows:
        first = (*flags, True).index(True)
        counts[KEYS[first]] += 1
    return counts


async def check_counts(sessions, kind, expected):
    metric = next(m for m in coverage_reading.METRICS if m.data_type == kind)
    async with sessions() as session:
        actual = await coverage_reading.metric_exclusions(session, metric, WINDOW)
        assert actual == await reference(session, metric, WINDOW)
    assert tuple(actual) == KEYS
    assert tuple(actual.values()) == expected


@pytest.mark.parametrize("kind", KINDS)
async def test_current_dates_or_true_orphans_only(sessions, archive, kind):
    other = "weight" if kind != "weight" else "steps"
    await archive(
        normalized(kind, "orphan"),
        normalized(kind, "wrong-type"),
        raw(other, "wrong-type", START, {}, end=START + HOUR, is_quarantined=True),
        normalized(kind, "hidden-orphan", is_quarantined=True),
        normalized(kind, "foreign-orphan", provider=GARMIN, source_record_id="foreign-orphan"),
        normalized(kind, "foreign-pair", provider=GARMIN, source_record_id="foreign-pair"),
        raw(kind, "foreign-pair", START, {}, end=START + HOUR, is_quarantined=True),
        raw(kind, "raw-only", START, {}, end=START + HOUR, is_quarantined=True),
        normalized(kind, "moved-in", STOP, STOP + HOUR),
        raw(kind, "moved-in", START, {}, end=START + HOUR, source_deleted_at=SEEN),
        normalized(kind, "moved-out", is_quarantined=True),
        raw(kind, "moved-out", STOP, {}, end=STOP + HOUR),
        normalized(kind, "lost-start", is_quarantined=True),
        raw(kind, "lost-start", None, {}, end=START),
        normalized(kind, "lost-end", is_quarantined=True),
        raw(kind, "lost-end", START, {}, end=None),
        normalized(kind, "outside", STOP, STOP + HOUR),
    )
    # A missing start can still have a wake date. Weight requires only its start.
    await check_counts(sessions, kind, (1 + int(kind != "steps"), 2, 1, 0))


async def test_step_overlap_is_strict_for_long_and_boundary_intervals(sessions, archive):
    for name, left, right in (
        ("before", START - HOUR, START),
        ("after", STOP, STOP + HOUR),
        ("short", START - HOUR, START + HOUR),
        ("long", START - 100 * HOUR, STOP + 100 * HOUR),
        ("reversed", START + 2 * HOUR, START + HOUR),
    ):
        await archive(
            normalized("steps", name, left, right),
            normalized("steps", name + "-joined", STOP, STOP + HOUR),
            raw("steps", name + "-joined", left, {}, end=right, is_quarantined=True),
        )
    # Even a reversed interval meeting both inequalities was an exclusion candidate.
    await check_counts(sessions, "steps", (3, 3, 0, 0))


def link(old, holder, fingerprint="a", *, holder_key=None):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=holder.id,
        data_type=old.data_type,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=holder_key or holder.google_data_point_id,
        reason="duplicate",
        old_fingerprint="a",
        new_fingerprint=fingerprint,
        same_reading=True,
        new_payload_hash=holder.payload_hash,
    )


@pytest.mark.parametrize("kind", KINDS)
async def test_first_match_and_in_force_holders_preserve_full_response(
    sessions, archive, api, monkeypatch, kind
):
    keys = ("normal-q", "raw-q", "deleted", "held", "joined", "split", "released", "bad-link")
    sources = {key: raw(kind, key, START, {}, end=START + HOUR) for key in keys}
    sources["raw-q"].is_quarantined = True
    for key in ("normal-q", "raw-q", "deleted"):
        sources[key].source_deleted_at = SEEN
    # Only the holder's key, raw flags and current device relationship matter.
    live = raw(kind, "live", STOP, {}, end=STOP + HOUR)
    second = raw(kind, "second", STOP, {}, end=STOP + HOUR)
    gone = raw(kind, "gone", STOP, {}, end=STOP + HOUR, source_deleted_at=SEEN)
    hidden = raw(kind, "hidden", STOP, {}, end=STOP + HOUR, is_quarantined=True)
    await archive(
        *(normalized(kind, name, is_quarantined=name == "normal-q") for name in keys),
        *sources.values(),
        live,
        second,
        gone,
        hidden,
    )
    await archive(
        *(link(sources[key], live) for key in ("normal-q", "raw-q", "deleted", "held")),
        link(sources["held"], second),
        link(sources["joined"], live, "b"),
        link(sources["split"], live, "c"),
        link(sources["released"], gone),
        link(sources["released"], hidden),
        link(sources["bad-link"], live, holder_key="absent"),
        *(
            RawSourceDevice(data_type=kind, fingerprint=f, device="a", decided_at=SEEN)
            for f in "ab"
        ),
    )
    await check_counts(sessions, kind, (2, 0, 1, 2))
    params = QUERY | {"data_type": kind}
    actual = await api.get(PATH, params=params)
    assert actual.status_code == 200
    assert actual.json()["types"][0]["exclusions"]["invalid_shape"] == 3
    monkeypatch.setattr(retrieval_coverage, "metric_exclusions", reference)
    assert actual.content == (await api.get(PATH, params=params)).content


async def test_quarantine_flags_keep_both_true_and_false_checks(sessions, archive):
    # SQLite can also store a flag that is neither IS 1 nor IS 0. The original
    # complement assigns such live rows to its residual class.
    sqlite = sessions.kw["bind"].dialect.name == "sqlite"
    flag = literal(2) if sqlite else True
    await archive(
        normalized("steps", "normalized-flag", is_quarantined=flag),
        raw("steps", "normalized-flag", START, {}, end=START + HOUR),
        normalized("steps", "raw-flag"),
        raw("steps", "raw-flag", START, {}, end=START + HOUR, is_quarantined=flag),
    )
    await check_counts(sessions, "steps", (0, 0, 0, 2) if sqlite else (2, 0, 0, 0))
