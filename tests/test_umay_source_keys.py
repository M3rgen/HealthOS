"""P12a round 13: Umay reads other than ``devices`` that named a
device's source fingerprint. ``coverage`` sends each stream's source keyed with the
installation key (the same keyed label as ``devices``) and refuses without the key; bounded
Google records refuse when only the evidence key cannot be derived. The dashboard's own coverage
keeps its plain short fingerprint. Synthetic values only."""

import json
from datetime import timedelta

import pytest
from derived_records import DAY, T0, steps, store
from support.archive_evidence import opaque_label
from support.coverage_fixtures import api as api
from support.umay_sources import as_plain
from test_umay_archive_pages import PROTOCOL, dated, evidence_settings

from app.parsers.identity import source_fingerprint
from app.services.interpretation import refusal
from app.services.umay import archive_cursor
from app.services.umay.codex_health import read_health

WATCH = {
    "platform": "HEALTH_CONNECT",
    "recordingMethod": "AUTOMATIC",
    "device": {"displayName": "Synthetic Watch"},
    "application": {"packageName": "com.example.synthetic.00000000-1111-4222-8333-000000000001"},
}
COVERAGE = {"action": "coverage", "start_date": str(DAY), "end_date": str(DAY)}


def _broken_evidence(monkeypatch):
    """Only the evidence key fails to derive; the cursor cipher still works."""
    hkdf = archive_cursor.HKDF

    def derive(*args, **kwargs):
        if kwargs["info"] == archive_cursor._EVIDENCE_PURPOSE:
            raise RuntimeError("synthetic key derivation failure")
        return hkdf(*args, **kwargs)

    monkeypatch.setattr(archive_cursor, "HKDF", derive)


async def test_umay_coverage_keys_each_source_and_the_dashboard_keeps_its_own(sessions, api):
    await store(sessions, "steps", steps(source=WATCH))
    plain = source_fingerprint(WATCH)
    settings = evidence_settings()
    keyed = opaque_label("device", "fingerprint:" + plain, settings=settings)[7:15]
    reply = await read_health(sessions, COVERAGE | {"data_type": "steps"}, settings=settings)
    (regime,) = reply["metrics"][0]["source_regimes"]
    assert regime["source"] == "kaynak-" + keyed
    assert (regime["device"], regime["platform"]) == ("Synthetic Watch", "HEALTH_CONNECT")
    assert plain[:8] not in json.dumps(reply)
    params = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    response = await api.get("/api/sync/coverage", params=params | {"data_type": "steps"})
    assert response.status_code == 200, response.text
    (dashboard,) = response.json()["types"][0]["source_regimes"]
    assert dashboard == regime | {"source": "kaynak-" + plain[:8]}


async def test_umay_coverage_refuses_without_the_key(sessions, monkeypatch):
    await store(sessions, "steps", steps(source=WATCH))
    settings = evidence_settings()
    missing = settings.model_copy(update={"app_ui_token": None, "app_env": "production"})
    reply = await read_health(sessions, COVERAGE | {"data_type": "steps"}, settings=missing)
    assert reply == refusal("archive_record_unavailable")
    _broken_evidence(monkeypatch)
    reply = await read_health(sessions, COVERAGE, settings=settings)
    assert reply == refusal("archive_record_unavailable")


async def test_bounded_google_records_refuse_when_only_the_evidence_key_fails(
    sessions, monkeypatch
):
    await store(sessions, "steps", steps(source=WATCH, start=T0))
    settings = evidence_settings()
    request = dated(provider="google", data_type="steps")
    assert (await read_health(sessions, request, settings=settings))["records"]
    _broken_evidence(monkeypatch)
    reply = await read_health(sessions, request, settings=settings)
    assert reply == PROTOCOL | {
        "error": "archive_page_refused",
        "code": "archive_record_unavailable",
    }
    assert source_fingerprint(WATCH) not in json.dumps(reply)


async def test_umay_coverage_order_does_not_change_with_the_key(sessions):
    """Round 14 (P12A11): two same-day sources that show the same device, form factor and
    platform (they differ only in a member coverage does not show) but have one and two records.
    Under eight keys the rows come in one order, by what they show (the count included); only
    the keyed labels differ."""
    other = WATCH | {"application": {"packageName": "com.example.synthetic.other"}}
    await store(
        sessions,
        "steps",
        steps(source=WATCH),
        steps("two", source=other),
        steps("three", start=T0 + timedelta(hours=2), source=other),
    )
    orders = set()
    for index in range(8):
        settings = evidence_settings(f"synthetic coverage key {index}".encode())
        reply = await read_health(sessions, COVERAGE | {"data_type": "steps"}, settings=settings)
        regimes = reply["metrics"][0]["source_regimes"]
        orders.add(tuple(json.dumps(row | {"source": None}, sort_keys=True) for row in regimes))
    (order,) = orders
    assert [json.loads(row)["record_count"] for row in order] == [1, 2]
    # The comparison helper checks Umay's own order before it puts labels back.
    assert len(await as_plain(sessions, regimes, settings)) == 2
    with pytest.raises(AssertionError):
        await as_plain(sessions, regimes[::-1], settings)
