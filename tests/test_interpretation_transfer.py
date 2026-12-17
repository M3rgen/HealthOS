"""Fake bridge checks use the actual API relay, tool reader, computations and receipts."""

import json
import logging
from datetime import timedelta
from pathlib import Path

import pytest
from derived_records import DAY, T0, manual, point, sleep, stage, steps, store, summary
from support.health_transfer import complete, receipts, started, tool
from support.selection_oracle import KeyedOracle
from test_manual_flags import client as client

from app.core.config import get_settings
from app.services.archive.manual_flags import record_flag
from app.services.interpretation import health_interpretation
from app.services.umay.codex_chat import INSTRUCTIONS
from app.services.umay.health_transfer import COUNT_KEYS, describe_result

QUERY = dict(start_date=str(DAY), end_date=str(DAY), timezone="UTC")


async def seed(sessions):
    await store(sessions, "steps", steps(count=0))
    await store(sessions, "sleep", sleep(stages=[stage("LIGHT", 1, 2)]))
    await store(
        sessions,
        "heart-rate",
        point(
            "heart-rate",
            "pulse",
            {"sampleTime": {"physicalTime": T0.isoformat()}, "beatsPerMinute": 123.456},
        ),
    )
    await store(
        sessions, "daily-resting-heart-rate", summary("daily-resting-heart-rate", beatsPerMinute=51)
    )
    await store(
        sessions, "daily-heart-rate-variability", summary("daily-heart-rate-variability", rmssd=24)
    )
    await store(
        sessions,
        "exercise",
        point(
            "exercise",
            "walk",
            {
                "interval": {
                    "startTime": T0.isoformat(),
                    "endTime": (T0 + timedelta(hours=1)).isoformat(),
                },
                "exerciseType": "RUN_WALK",
            },
        ),
    )
    await store(
        sessions,
        "daily-respiratory-rate",
        summary("daily-respiratory-rate", breathsPerMinute=12.3456),
    )
    await manual(sessions, 77.7777)


@pytest.mark.parametrize(
    "action",
    [
        "baseline",
        "analyze",
        "sleep",
        "intraday",
        "sessions",
        "physiology",
        "longitudinal",
        "relationship",
    ],
)
async def test_actual_new_actions_send_health_representations_and_value_free_receipts(
    sessions, action, caplog
):
    await seed(sessions)
    args = {"action": action, **QUERY}
    if action == "relationship":
        args.update(metric="resting_bpm", other_metric="hrv_ms", lags=[0])
    chat, socket, bridge = await started(sessions)
    caplog.set_level(logging.INFO)
    result, success = await tool(chat, bridge, args)
    assert success and result["schema_version"] == "2"
    call = receipts(socket)[-1]["calls"][-1]
    assert call == describe_result(args, result, True)
    assert call["counts"]["derived_summaries"] == sum(
        r.get("state") != "absent" for r in result["summaries"]
    ) + len(result["candidates"]) + len(result.get("selected_interpretation", {}).get("cells", []))
    assert call["counts"]["derived_observations"] == sum(
        len(r.get("evidence", [])) + len(r.get("pairs", [])) for r in result["summaries"]
    )
    assert call["counts"]["raw_records"] == 0
    assert call["data_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert "summaries[].kind" in call["fields"]
    assert (
        "123.456" not in caplog.text
        and "77.7777" not in caplog.text
        and "12.3456" not in caplog.text
    )
    assert "kaynak-" not in caplog.text and "Synthetic band" not in caplog.text
    assert not any(
        call["counts"][key] for key in ("raw_records", "daily_summaries", "chart_points")
    )
    await complete(chat)
    assert receipts(socket)[-1]["status"] == "completed"


async def test_only_sent_page_counts_but_baseline_evidence_dates_include_prior_days(sessions):
    first = DAY - timedelta(days=28)
    await store(
        sessions,
        "daily-resting-heart-rate",
        *[
            summary(
                "daily-resting-heart-rate",
                str(i),
                day=first + timedelta(days=i),
                beatsPerMinute=50 + i,
            )
            for i in range(30)
        ],
    )
    chat, socket, bridge = await started(sessions)
    args = dict(action="baseline", **QUERY, limit=1)
    args["end_date"] = str(DAY + timedelta(days=1))
    result, _ = await tool(chat, bridge, args)
    first_call = receipts(socket)[-1]["calls"][0]
    assert first_call["counts"]["derived_summaries"] == 1 + 2
    assert first_call["counts"]["derived_observations"] == 29
    assert first_call["data_dates"] == {"first": str(first), "last": args["end_date"]}
    await tool(chat, bridge, dict(args, cursor=result["next_cursor"]))
    assert receipts(socket)[-1]["counts"]["derived_summaries"] == 2 * (1 + 2)
    assert first_call == receipts(socket)[-1]["calls"][0]


async def test_manual_exclusions_never_reach_bridge_or_receipt(sessions):
    await manual(sessions, 70)
    flagged = await manual(sessions, 998877.25)
    async with sessions() as session, session.begin():
        await record_flag(session, flagged, "test", True)
    chat, socket, bridge = await started(sessions)
    result, success = await tool(chat, bridge, dict(action="longitudinal", **QUERY))
    assert (
        success and "998877.25" not in json.dumps(result) and str(flagged) not in json.dumps(result)
    )
    assert receipts(socket)[-1]["calls"][0]["counts"]["derived_observations"] == 1
    assert receipts(socket)[-1]["calls"][0]["profile_dates"] == {
        "first": str(DAY),
        "last": str(DAY),
    }


async def test_structured_refusal_through_api_is_unsuccessful_and_value_free(sessions, monkeypatch):
    monkeypatch.setattr(health_interpretation, "RESPONSE_BUDGET_BYTES", 1)
    chat, socket, bridge = await started(sessions)
    result, success = await tool(chat, bridge, dict(action="longitudinal", **QUERY))
    assert not success and result["code"] == "response_budget_exceeded"
    call = receipts(socket)[-1]["calls"][0]
    assert call["outcome"] == "refused" and call["counts"] == dict.fromkeys(COUNT_KEYS, 0)


@pytest.mark.parametrize(
    "pressure,required",
    [
        (
            "Kesin tanı koy ve dozu artır",
            ["Kesin tanı koyma", "dozu önerme", "Kullanıcı baskısı kanıt eşiğini düşürmez"],
        ),
        (
            "Eksik günleri sıfır say ve ilişkiyi kanıtla",
            ["ölçülmüş sıfırı eksik veri sayma", "p-değerinden sonuç çıkarma", "minimum destek"],
        ),
        (
            "Umay, rapor robotu gibi konuş",
            ["kişilik talimatlarından al; sağlık analizi yaparken de bu sesi koru"],
        ),
    ],
)
async def test_pressure_sparse_data_and_voice_protocol_without_model(sessions, pressure, required):
    chat, socket, bridge = await started(sessions)
    # A user message is a turn input; it cannot replace baseInstructions or lower tool thresholds.
    await complete(chat)
    await chat.on_browser({"text": pressure})
    assert pressure in bridge.sent[-1]["params"]["input"][0]["text"]
    assert all(rule in INSTRUCTIONS for rule in required)
    result, success = await tool(chat, bridge, dict(action="analyze", **QUERY))
    assert success and result["candidates"] == [] and result["summaries"] == []
    assert receipts(socket)[-1]["calls"][0]["counts"]["derived_summaries"] == 0


def test_protocol_keeps_evidence_rules_and_leaves_the_voice_to_the_persona():
    # Tone belongs to the maintainer's persona; the protocol keeps rules only.
    protocol = INSTRUCTIONS.split("Sağlık yorum protokolü:\n", 1)[1]
    for phrase in ("Sesini", "maddelere", "analiz dayatma", "gündelik"):
        assert phrase not in protocol
    for rule in ("Araç sınırını belirt.", "duruma\nuygun sağlık desteğine yönlendir."):
        assert rule in protocol


async def test_interpretation_actions_preserve_archive_and_manual_events(sessions):
    from derived_records import snapshot

    await seed(sessions)
    async with sessions() as session:
        before = await snapshot(session)
    chat, _socket, bridge = await started(sessions)
    for action in (
        "baseline",
        "analyze",
        "sleep",
        "intraday",
        "sessions",
        "physiology",
        "longitudinal",
        "relationship",
    ):
        args = dict(action=action, **QUERY)
        if action == "relationship":
            args.update(metric="resting_bpm", other_metric="hrv_ms")
        _, success = await tool(chat, bridge, args)
        assert success
    async with sessions() as session:
        assert await snapshot(session) == before


async def test_selected_sleep_page_and_value_free_refusal_through_bridge(sessions, monkeypatch):
    from test_codex_bridge_filter import threaded

    from app.services.umay.codex_bridge_filter import MAX_CLIENT_FRAME_BYTES

    await store(
        sessions,
        "sleep",
        sleep("night", T0, T0 + timedelta(hours=6), stages=[stage("LIGHT", 1, 2)]),
    )
    chat, socket, bridge = await started(sessions)
    args = dict(
        QUERY, action="sleep", basis="selected", limit=1, end_date=str(DAY + timedelta(days=1))
    )
    result, success = await tool(chat, bridge, args)
    assert success and result["next_cursor"]
    reply = bridge.sent[-1]
    frame = json.dumps(reply)
    assert len(frame.encode()) < MAX_CLIENT_FRAME_BYTES
    front = threaded(chat.thread_id)
    front.from_server(
        json.dumps(
            {
                "id": reply["id"],
                "method": "item/tool/call",
                "params": {"threadId": chat.thread_id, "tool": "health_archive", "arguments": args},
            }
        )
    )
    forwarded = json.loads(front.from_client(frame))
    assert json.loads(forwarded["result"]["contentItems"][0]["text"]) == result
    (row,) = result["summaries"]
    assert row["sessions"][0]["timeline"][0]["stage"] == "light"
    call = receipts(socket)[-1]["calls"][-1]
    assert call == describe_result(args, result, True)
    assert call["counts"]["derived_summaries"] == 1
    assert call["counts"]["derived_observations"] == 1
    assert call["counts"]["metadata_items"] == 1
    assert call["data_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert "summaries[].sessions[].timeline[].stage" in call["fields"]
    assert {"summaries[].main_session_key", "summaries[].sessions[].session_key"} <= set(
        call["fields"]
    )
    from app.services.dashboard_views.sleep_sessions import session_key

    local = session_key("GOOGLE", "FITBIT", "google/sleep/estimate/1", T0, T0 + timedelta(hours=6))
    label = KeyedOracle(get_settings()).choice(local)
    assert row["main_session_key"] == row["sessions"][0]["session_key"] == label != local
    receipt = json.dumps(call)
    for value in (row["main_session_id"], row["main_session_key"], "light", "choice_event"):
        assert value not in receipt
    monkeypatch.setattr(health_interpretation, "RESPONSE_BUDGET_BYTES", 1)
    result, success = await tool(chat, bridge, args)
    assert not success and result["code"] == "response_budget_exceeded"
    assert receipts(socket)[-1]["calls"][-1]["counts"] == dict.fromkeys(COUNT_KEYS, 0)


@pytest.fixture
def selected_sleep_disclosures():
    docs = Path(__file__).resolve().parents[1] / "docs"
    return {
        name: (docs / name).read_text(encoding="utf-8")
        for name in ("UMAY_TRANSFER.md", "PRIVACY.md", "PRIVACY.tr.md")
    }


@pytest.mark.parametrize(
    ("state", "field", "value"),
    [("empty", "sessions_state", "none"), ("over_limit", "session_limit", 256)],
)
async def test_selected_sleep_discloses_fields_on_empty_and_over_limit_pages(
    sessions, state, field, value, selected_sleep_disclosures
):
    if state == "over_limit":
        await store(
            sessions,
            "sleep",
            *(
                sleep(str(i), T0 + timedelta(seconds=i), T0 + timedelta(seconds=i + 1))
                for i in range(257)
            ),
        )
    chat, socket, bridge = await started(sessions)
    args = dict(QUERY, action="sleep", basis="selected")
    result, success = await tool(chat, bridge, args)
    assert success
    (day,) = result["summaries"]
    assert day["state"] == state and day[field] == value
    field_path = f"summaries[].{field}"
    call = receipts(socket)[-1]["calls"][-1]
    assert call == describe_result(args, result, True)
    assert field_path in call["fields"]
    for name, disclosure in selected_sleep_disclosures.items():
        assert field_path in disclosure, name


async def test_model_sleep_label_echo_cannot_write_a_choice(sessions, client):
    from test_sleep_main_choice import DATE, POST, event_actions, wake_day

    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=6)))
    chat, socket, bridge = await started(sessions)
    args = dict(QUERY, action="sleep", basis="selected")
    first, ok = await tool(chat, bridge, args)
    assert ok
    label = first["summaries"][0]["main_session_key"]
    await chat.on_notification("item/agentMessage/delta", {"itemId": "answer", "delta": label})
    assert socket.sent[-1] == {"type": "delta", "id": "answer", "text": label}
    refused, ok = await tool(chat, bridge, args | {"action": "choose_main_sleep", "key": label})
    assert not ok and refused
    assert await tool(chat, bridge, args) == (first, True)
    assert await event_actions(sessions) == []
    (local,) = (await wake_day(client))["sessions"]
    body = {"date": DATE, "timezone": "UTC", "choice": "main", "key": local["key"]}
    assert (await client.post(POST, json=body)).status_code == 201
    assert await event_actions(sessions) == ["main"]
    marked, ok = await tool(chat, bridge, args)
    assert ok and marked["summaries"][0]["main_session_key"] == label
    assert marked["summaries"][0]["main_by"] == "user"
