"""The opt-in HTTP contract and unchanged plain response."""

import json
from datetime import date
from hashlib import sha256

import httpx
import pytest
from derived_records import sleep, steps, store
from fastapi import FastAPI
from test_dashboard_explanation import (
    BOARD,
    DETAIL,
    END,
    OPT_IN,
    board,
    board_client,
    explanation,
)

from app import main
from app.api import dashboard, dashboard_explanation, read_limits
from app.core.config import Settings
from app.core.plugin_evidence_codec import WireError
from app.core.security_headers import SecurityHeadersMiddleware
from app.db.request_sessions import ReadTimedOut
from app.db.session import get_session
from app.schemas.dashboard_explanation import DashboardExplanation
from app.services.dashboard_views import explanation_capture
from app.services.dashboard_views.explanation_cache import (
    CAPTURE_UNAVAILABLE,
    MAX_BOARD_BYTES,
    CellLookup,
    ExplanationCache,
    ExplanationRefusal,
    FrozenBoard,
)
from app.services.identities.source_precedence import Observation, Policy, category, resolve


@pytest.fixture
async def board_fixture(sessions):
    async with board_client(sessions) as connection:
        yield connection


async def test_openapi_and_cross_field_invariants(board_fixture):
    api = (await board_fixture.get("/openapi.json")).json()
    get = api["paths"][DETAIL]["get"]
    responses = get["responses"]
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DashboardExplanation"
    }
    for status in ("409", "410", "422"):
        assert responses[status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/DashboardExplanationError"
        }
    fields = api["components"]["schemas"]["DashboardExplanation"]
    assert fields["additionalProperties"] is False
    assert set(fields["required"]) == set(fields["properties"])


async def test_wire_snapshots_and_old_bytes(board_fixture, monkeypatch):
    identifier = format(5, "032x")
    monkeypatch.setattr(
        dashboard_explanation, "_CACHE", ExplanationCache(lambda: 0.0, lambda: identifier)
    )
    plain = await board_fixture.get(BOARD, params=END)
    opted = await board(board_fixture)
    assert plain.status_code == opted.status_code == 200
    assert plain.content == opted.content
    assert "x-healthos-board" not in plain.headers
    assert opted.headers["x-healthos-board"] == identifier
    assert opted.headers["cache-control"] == "private, no-store"
    detail = await explanation(board_fixture, opted)
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "private, no-store"
    displayed = {
        "value": None,
        "source": None,
        "provider": None,
        "origin_kind": None,
        "unit": "count",
        "definition": None,
        "method_version": None,
        "observation_id": None,
    }
    expected = {
        "day": END["end_date"],
        "timezone": "UTC",
        "metric": "steps",
        "selection_key": plain.json()["selection_key"],
        "state": "empty",
        "reason": "no_selected_measurement",
        "displayed": displayed,
        "rule": "empty",
        "google_rivals": None,
        "alternatives": [],
        "alternatives_total": 0,
        "next_offset": None,
        "evidence": {
            "ids": [],
            "count": 0,
            "digest": sha256(b'["set",1,[]]').hexdigest(),
            "complete": True,
            "unavailable": None,
        },
        "history": [],
        "history_more": False,
        "history_coverage": {
            "corrections": "recorded",
            "quarantine": "partial",
            "sleep_choices": "inapplicable",
            "budgets": "unavailable",
        },
        "sleep": None,
    }
    assert detail.content == json.dumps(expected, separators=(",", ":")).encode()


async def test_private_no_store_on_every_reply(sessions, board_fixture):
    """Success, capture refusal, both 422 paths and lookup refusals; plain board unchanged."""
    invalid = {"days": 40}
    overflow = {"end_date": "0001-01-01", "days": 7}
    plain = [await board_fixture.get(BOARD, params=query) for query in (END, invalid, overflow)]
    opted = [
        await board_fixture.get(BOARD, params=query, headers=OPT_IN)
        for query in (END, invalid, overflow)
    ]
    assert [r.status_code for r in plain] == [r.status_code for r in opted] == [200, 422, 422]
    assert [r.content for r in plain] == [r.content for r in opted]
    assert all("cache-control" not in r.headers for r in plain)
    assert all(r.headers["cache-control"] == "private, no-store" for r in opted)

    async with board_client(sessions) as client:
        remote = httpx.ASGITransport(app=client._transport.app, client=("192.0.2.7", 4321))
        async with httpx.AsyncClient(transport=remote, base_url="http://localhost") as peer:
            refused = await peer.get(BOARD, params=END, headers=OPT_IN)
    assert refused.status_code == 200
    assert refused.headers["x-healthos-board"] == "capture_unavailable"
    assert refused.headers["cache-control"] == "private, no-store"

    data = opted[0].json()
    lookup = {
        "day": data["end_date"],
        "timezone": data["timezone"],
        "metric": "steps",
        "selection_key": data["selection_key"],
    }
    reference = {"X-HealthOS-Board": opted[0].headers["x-healthos-board"]}
    replies = [
        await board_fixture.get(DETAIL, params=lookup, headers=reference),
        await board_fixture.get(DETAIL, params=lookup | {"metric": "weight"}, headers=reference),
        await board_fixture.get(DETAIL, params=lookup),
        await board_fixture.get(DETAIL, params=lookup | {"offset": "1"}, headers=reference),
        await board_fixture.get(DETAIL, params=lookup | {"timezone": "Etc/UTC"}, headers=reference),
        await board_fixture.get(DETAIL, params=lookup, headers={"X-HealthOS-Board": "0" * 32}),
    ]
    assert [r.status_code for r in replies] == [200, 422, 422, 422, 409, 410]
    assert all(r.headers["cache-control"] == "private, no-store" for r in replies)


async def test_cache_policy_at_application_boundary(sessions, monkeypatch):
    credential = "synthetic-" + "x" * 32
    settings = Settings(_env_file=None, app_env="test", app_ui_token=credential)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    application = main.create_app()

    async def session_override():
        async with sessions() as session:
            yield session

    application.dependency_overrides[get_session] = session_override
    reference = FastAPI()
    reference.include_router(dashboard.router)
    reference.add_middleware(SecurityHeadersMiddleware)
    reference.state.settings = settings
    reference.dependency_overrides[get_session] = session_override
    base = "http://localhost"
    auth = {"Authorization": f"Bearer {credential}"}
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with (
        httpx.AsyncClient(transport=transport, base_url=base) as client,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=reference), base_url=base) as old,
    ):
        plain = await old.get(BOARD, params=END)
        assert plain.status_code == 200 and plain.headers["cache-control"] == "no-store"
        for headers in (
            [],
            [("X-HealthOS-Explain", "0")],
            [("X-HealthOS-Explain", "1, 1")],
            [("X-HealthOS-Explain", "1")] * 2,
        ):
            reply = await client.get(BOARD, params=END, headers=[*auth.items(), *headers])
            assert (reply.status_code, reply.content, reply.headers.raw) == (
                plain.status_code,
                plain.content,
                plain.headers.raw,
            )

        opted = await client.get(BOARD, params=END, headers=auth | OPT_IN)
        data = opted.json()
        lookup = {
            "day": data["end_date"],
            "timezone": data["timezone"],
            "metric": "steps",
            "selection_key": data["selection_key"],
        }
        denied = await client.get(BOARD)
        replies = [await client.get(BOARD, headers=OPT_IN), await client.get(DETAIL)]
        for reply in replies:
            assert (reply.status_code, reply.content) == (401, denied.content)
            assert reply.headers["www-authenticate"] == denied.headers["www-authenticate"]
        method = await client.post(DETAIL, headers=auth | OPT_IN)
        neighbor = await client.get(BOARD + "/absent", headers=auth | OPT_IN)
        assert method.headers["cache-control"] == neighbor.headers["cache-control"] == "no-store"

        def broken_lookup(*args):
            raise RuntimeError("synthetic lookup failure")

        async def broken_board(*args, **kwargs):
            raise RuntimeError("synthetic composition failure")

        with monkeypatch.context() as patch:
            patch.setattr(dashboard_explanation._CACHE, "read", broken_lookup)
            patch.setattr(dashboard, "dashboard_data", broken_board)
            failures = [
                await client.get(BOARD, params=END, headers=auth | OPT_IN),
                await client.get(
                    DETAIL,
                    params=lookup,
                    headers=auth | {"X-HealthOS-Board": opted.headers["x-healthos-board"]},
                ),
            ]
            for reply in failures:
                assert (reply.status_code, reply.content) == (500, b"Internal Server Error")

        async def timed_out():
            raise ReadTimedOut(1)

        application.dependency_overrides[get_session] = timed_out
        timeout = await client.get(BOARD, params=END, headers=auth | OPT_IN)
        assert (timeout.status_code, timeout.json()) == (
            504,
            {"detail": read_limits.TIMEOUT_DETAIL},
        )
        assert "x-healthos-board" not in timeout.headers
        assert [reply.headers.get("cache-control") for reply in replies + failures + [timeout]] == [
            "private, no-store"
        ] * 5


MALFORMED = {"detail": "Girdi geçersiz. Lütfen değerleri kontrol edin."}


async def test_malformed_lookups_are_refused_before_the_reference(board_fixture):
    """422 with the fixed text comes before any reference lookup, even for an unknown one."""
    data = (await board(board_fixture)).json()
    lookup = {
        "day": data["end_date"],
        "timezone": data["timezone"],
        "metric": "steps",
        "selection_key": data["selection_key"],
    }
    unknown = format(7, "032x")
    cases = [
        (lookup | {"metric": "weight"}, [("X-HealthOS-Board", unknown)]),
        (lookup | {"day": "2999-01-01"}, [("X-HealthOS-Board", unknown)]),
        (lookup | {"day": "2026-9-29"}, [("X-HealthOS-Board", unknown)]),
        (lookup | {"timezone": "Etc/Unknown"}, [("X-HealthOS-Board", unknown)]),
        (lookup | {"extra": "1"}, [("X-HealthOS-Board", unknown)]),
        (list(lookup.items()) + [("metric", "steps")], [("X-HealthOS-Board", unknown)]),
        (lookup | {"offset": "-1"}, [("X-HealthOS-Board", unknown)]),
        (lookup, []),
        (lookup, [("X-HealthOS-Board", unknown), ("X-HealthOS-Board", unknown)]),
        (lookup, [("X-HealthOS-Board", "not-a-reference")]),
    ]
    for params, headers in cases:
        reply = await board_fixture.get(DETAIL, params=params, headers=headers)
        assert (reply.status_code, reply.json()) == (422, MALFORMED), (params, headers)
    absent = await board_fixture.get(DETAIL, params=lookup, headers={"X-HealthOS-Board": unknown})
    assert (absent.status_code, absent.json()) == (410, {"detail": "board_unavailable"})


async def test_cross_site_requests_get_no_capture_and_no_lookup(board_fixture):
    cross = {"Sec-Fetch-Site": "cross-site"}
    plain = await board_fixture.get(BOARD, params=END)
    refused = await board_fixture.get(BOARD, params=END, headers=OPT_IN | cross)
    assert refused.status_code == 200 and refused.content == plain.content
    assert refused.headers["x-healthos-board"] == "capture_unavailable"
    opted = await board(board_fixture)
    data = opted.json()
    lookup = {
        "day": data["end_date"],
        "timezone": data["timezone"],
        "metric": "steps",
        "selection_key": data["selection_key"],
    }
    reference = {"X-HealthOS-Board": opted.headers["x-healthos-board"]}
    stolen = await board_fixture.get(DETAIL, params=lookup, headers=reference | cross)
    assert (stolen.status_code, stolen.json()) == (410, {"detail": "board_unavailable"})
    assert (await board_fixture.get(DETAIL, params=lookup, headers=reference)).status_code == 200


def test_board_bytes_cap_and_whole_board_eviction():
    cache = ExplanationCache(lambda: 0.0)
    query = CellLookup(date(2026, 9, 29), "UTC", "steps", "0" * 16, 0)
    sized = [
        FrozenBoard("UTC", "0" * 16, {}, size) for size in (MAX_BOARD_BYTES + 1, MAX_BOARD_BYTES)
    ]
    assert cache.publish("owner", sized[0]) == CAPTURE_UNAVAILABLE  # N + 1 bytes
    full = cache.publish("owner", sized[1])  # exactly N bytes
    assert full != CAPTURE_UNAVAILABLE
    with pytest.raises(ExplanationRefusal) as kept:
        cache.read("owner", full, query)
    assert kept.value.code == "displayed_selection_changed"  # present, only the cell is absent
    one = cache.publish("owner", FrozenBoard("UTC", "0" * 16, {}, 1))
    for reference, code in ((full, "board_unavailable"), (one, "displayed_selection_changed")):
        with pytest.raises(ExplanationRefusal) as refused:
            cache.read("owner", reference, query)
        assert refused.value.code == code


@pytest.mark.parametrize("failure", ["model", "codec"])
async def test_oversized_or_invalid_capture_keeps_the_board(
    board_fixture, monkeypatch, caplog, failure
):
    plain = await board_fixture.get(BOARD, params=END)
    monkeypatch.setattr(explanation_capture, "MAX_BOARD_BYTES", 10)
    oversized = await board_fixture.get(BOARD, params=END, headers=OPT_IN)
    monkeypatch.undo()

    def invalid(*args, **kwargs):
        if failure == "codec":
            raise WireError("synthetic capture input")
        return DashboardExplanation.model_validate({"day": "synthetic capture input"})

    monkeypatch.setattr(explanation_capture, "_header", invalid)
    refused = await board_fixture.get(BOARD, params=END, headers=OPT_IN)
    for reply in (oversized, refused):
        assert reply.status_code == 200 and reply.content == plain.content
        assert reply.headers["x-healthos-board"] == "capture_unavailable"
        assert reply.headers["cache-control"] == "private, no-store"
    events = [r for r in caplog.records if r.name == explanation_capture.__name__]
    assert [r.getMessage() for r in events] == ["DASHBOARD_EXPLANATION_CAPTURE_INVALID"]
    assert all(r.exc_info is None for r in events)
    assert "synthetic capture input" not in caplog.text


@pytest.mark.parametrize(
    "policy,winner,other,rule",
    [
        (Policy(), "FITBIT", "FITBIT", "stable_tie"),
        (Policy(), "OTHER.aaaaaaaaaaaaaaaa", "OTHER.bbbbbbbbbbbbbbbb", "unlisted_name"),
        (Policy(), "FITBIT", "FIT", "fit_last"),
        (Policy(), "OTHER.aaaaaaaaaaaaaaaa", "FIT", "fit_last"),
        (Policy(), "GOOGLE", "OTHER.aaaaaaaaaaaaaaaa", "google_fallback"),
        (Policy(), "GARMIN", "GOOGLE", "listed_before_unlisted"),
        (Policy(), "HEALTH_KIT", "OTHER.aaaaaaaaaaaaaaaa", "listed_before_unlisted"),
        (Policy(), "FITBIT", "GARMIN", "configured"),
        (Policy(health=("GARMIN", "FITBIT")), "GARMIN", "FITBIT", "configured"),
    ],
)
def test_rule_codes_follow_the_actual_sort(policy, winner, other, rule):
    kind = category("steps")
    assert policy.sort_key(winner, kind) <= policy.sort_key(other, kind)
    first = resolve("steps", [Observation(winner, 2), Observation(other, 1)], policy)
    assert first.selected == Observation(winner, 2)
    assert policy.comparison(winner, other, kind) == rule


async def test_sleep_choices_belong_to_the_sleep_cell_only(sessions, board_fixture):
    await store(sessions, "sleep", sleep())
    await store(sessions, "steps", steps(count=64))
    opted = await board(board_fixture)
    coverage = {
        metric: (await explanation(board_fixture, opted, metric)).json()["history_coverage"]
        for metric in ("sleep_seconds", "steps", "resting_bpm")
    }
    assert coverage["sleep_seconds"]["sleep_choices"] == "recorded"
    assert coverage["steps"]["sleep_choices"] == "inapplicable"
    assert coverage["resting_bpm"]["sleep_choices"] == "inapplicable"
