"""Exercise the journal tool with synthetic statements and medication labels."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from derived_records import DAY, steps, store, summary
from pydantic import ValidationError
from support.health_transfer import complete, receipts, started, tool

from app.models.context_journal import ContextJournalEntry
from app.services.archive import Statement, add_label, record_statement, withdraw
from app.services.interpretation import ArchiveQuery
from app.services.umay.codex_bridge_filter import MAX_CLIENT_FRAME_BYTES
from app.services.umay.codex_health import HEALTH_TOOL, read_health
from app.services.umay.health_transfer import describe_result

QUERY = {
    "action": "context_journal",
    "start_date": "2026-03-29",
    "end_date": "2026-03-29",
    "timezone": "Europe/Brussels",
}
START = datetime(2026, 3, 28, 23, tzinfo=UTC)
STOP = datetime(2026, 3, 29, 22, tzinfo=UTC)
LABEL = "fixture-label-qz7"


def wire_fields(value, path=""):
    if isinstance(value, list):
        return {field for child in value for field in wire_fields(child, path + "[]")}
    fields = set()
    if isinstance(value, dict):
        for key, child in value.items():
            field = f"{path}.{key}" if path else key
            fields.add(field)
            fields.update(wire_fields(child, field))
    return fields


def documented_fields(heading):
    guide = (Path(__file__).resolve().parents[1] / "docs/UMAY_TRANSFER.md").read_text()
    table = guide.split(f"## {heading} fields sent to OpenAI\n", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `([^`]+)` \|", table, re.MULTILINE))


@pytest.fixture
def documented_journal_fields():
    return documented_fields("Context journal")


async def test_daily_selection_wire_fields_match_transfer_guide(sessions):
    await store(sessions, "steps", steps(count=75))
    args = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    chat, _, bridge = await started(sessions)
    result, sent = await tool(chat, bridge, args)
    assert sent
    fields = {
        re.sub(r"^days\[\]\.selection\.[^.]+", "days[].selection.*", field)
        for field in wire_fields(result)
        if field == "days[].selection" or field.startswith("days[].selection.")
    }
    assert fields == documented_fields("Daily selection")
    evidence = result["days"][0]["selection"]["steps"]["evidence"]
    assert evidence["count"] == 1 and len(evidence["digest"]) == 64


async def test_interpretation_selection_wire_fields_match_transfer_guide(sessions):
    await store(sessions, "steps", steps(count=75))
    args = {"action": "baseline", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    chat, _, bridge = await started(sessions)
    result, sent = await tool(chat, bridge, args)
    assert sent
    fields = {
        field
        for field in wire_fields(result)
        if field == "selected_interpretation" or field.startswith("selected_interpretation.")
    }
    assert fields == documented_fields("Interpretation selection") - {
        "selected_interpretation.cells[].missing_reason"
    }
    receipt = describe_result(args, result, True)
    cell = result["selected_interpretation"]["cells"][0]
    assert cell["evidence_count"] == 1
    assert receipt["counts"]["derived_summaries"] == len(result["summaries"]) + 1
    assert [part["surface"] for part in receipt["provider_scope"]["parts"]] == [
        "interpretation_daily",
        "interpretation_selection",
    ]
    assert receipt["data_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert cell["evidence_digest"] not in json.dumps(receipt)
    assert len(json.dumps(bridge.sent[-1]).encode()) < MAX_CLIENT_FRAME_BYTES


@pytest.mark.parametrize("basis", ["selected", "streams"])
async def test_explicit_relationship_wire_fields_match_transfer_guide(sessions, basis):
    kind = "daily-oxygen-saturation"
    await store(sessions, kind, summary(kind, "reading", DAY, averagePercentage=96))
    args = {
        "action": "relationship",
        "basis": basis,
        "metric": "spo2",
        "other_metric": "spo2",
        "lags": [0],
        "start_date": str(DAY),
        "end_date": str(DAY),
        "timezone": "UTC",
    }
    chat, socket, bridge = await started(sessions)
    result, sent = await tool(chat, bridge, args)
    assert sent
    (row,) = result["summaries"]
    (pair,) = row["pairs"]
    assert row["other_provider"] == "GOOGLE"
    assert pair["x_evidence_digest"] == pair["y_evidence_digest"]
    additions = {"other_provider", "x_evidence_digest", "y_evidence_digest"}
    doc = documented_fields("Explicit relationship")
    assert {field for field in wire_fields(result) if field.rsplit(".", 1)[-1] in additions} == doc
    assert {
        field
        for field in receipts(socket)[-1]["calls"][-1]["fields"]
        if field.rsplit(".", 1)[-1] in additions
    } == doc
    await complete(chat)


async def test_context_journal_action_returns_current_statements_in_pages(sessions, time_machine):
    time_machine.move_to(STOP + timedelta(days=1), tick=False)
    async with sessions.begin() as session:
        label, _ = await add_label(session, "medication", LABEL)
        original, _ = await record_statement(
            session,
            uuid4(),
            Statement(
                kind="medication",
                answer="value",
                event_at=START,
                precision="approximate",
                timezone="UTC",
            ),
        )
        corrected, _ = await record_statement(
            session,
            uuid4(),
            Statement(
                kind="medication",
                answer="value",
                event_at=START,
                precision="exact",
                label_id=label.id,
                timezone=QUERY["timezone"],
            ),
            supersedes=original.id,
        )
        for kind, answer, start in (
            ("caffeine", "absent", START - timedelta(hours=1)),
            ("meal", "unknown", START + timedelta(hours=1)),
        ):
            await record_statement(
                session,
                uuid4(),
                Statement(
                    kind=kind,
                    answer=answer,
                    window_start=start,
                    window_end=start + timedelta(hours=2),
                    timezone="UTC",
                ),
            )
        for kind, instant in (("alcohol", START), ("caffeine", STOP)):
            row, _ = await record_statement(
                session,
                uuid4(),
                Statement(
                    kind=kind, answer="value", event_at=instant, precision="exact", timezone="UTC"
                ),
            )
            if kind == "alcohol":
                await withdraw(session, uuid4(), row.id, "UTC")

    first = await read_health(sessions, QUERY | {"limit": 1})
    assert first["next_offset"] == 1
    assert first["provider_scope"]["parts"][0]["surface"] == "context_journal"
    assert first["provider_scope"]["parts"][0]["included"] == ["manual"]
    assert first["entries"] == [
        {
            "kind": "medication",
            "answer": "value",
            "event_at": START.isoformat(),
            "window_start": None,
            "window_end": None,
            "score": None,
            "label": LABEL,
            "precision": "exact",
            "entry_timezone": QUERY["timezone"],
            "utc_offset_minutes": 60,
            "entered_at": corrected.entered_at.isoformat(),
            "corrected": True,
        }
    ]
    assert "Kayıt yoksa girilmemiştir, 'yok' değildir." in first["note"]
    assert "etkileşim uyarısı ya da doz önerisi verme." in first["note"]

    last = await read_health(sessions, QUERY | {"offset": 1, "limit": 2})
    assert [(row["kind"], row["answer"]) for row in last["entries"]] == [
        ("caffeine", "absent"),
        ("meal", "unknown"),
    ]
    assert last["next_offset"] is None

    empty = await read_health(sessions, QUERY | {"offset": 3})
    assert empty["entries"] == []
    assert empty["next_offset"] is None
    assert empty["note"] == first["note"]


def test_context_journal_schema_exposes_the_action_and_limits_the_date_range():
    assert "context_journal" in HEALTH_TOOL["inputSchema"]["properties"]["action"]["enum"]
    assert "never comment on a medication" in HEALTH_TOOL["description"]
    ArchiveQuery.model_validate(QUERY | {"start_date": "2026-02-27"})
    with pytest.raises(ValidationError, match="31 gün"):
        ArchiveQuery.model_validate(QUERY | {"start_date": "2026-02-26"})


def test_context_journal_receipt_counts_statements_and_reports_dates_without_values():
    payload = {
        "entries": [
            {"event_at": START.isoformat(), "label": LABEL, "answer": "value"},
            {
                "window_start": (START - timedelta(hours=1)).isoformat(),
                "window_end": STOP.isoformat(),
                "answer": "unknown",
            },
        ],
    }
    receipt = describe_result(QUERY, payload, True)
    assert receipt["counts"]["context_entries"] == 2
    assert receipt["counts"]["raw_records"] == 0
    assert receipt["data_dates"] == {"first": "2026-03-28", "last": "2026-03-30"}
    assert receipt["requested"] == {"first": "2026-03-29", "last": "2026-03-29"}
    assert receipt["fields"] == [
        "entries[].answer",
        "entries[].event_at",
        "entries[].label",
        "entries[].window_end",
        "entries[].window_start",
    ]
    assert LABEL not in json.dumps(receipt)
    assert describe_result(QUERY, {"entries": []}, True)["data_dates"] is None


async def test_october_journal_wire_fields_and_receipt_cover_the_backdated_correction(
    sessions, documented_journal_fields
):
    entered_at = datetime(2026, 12, 4, 7, tzinfo=UTC)
    event_at = datetime(2026, 10, 25, 16, tzinfo=UTC)
    async with sessions.begin() as session:
        label, _ = await add_label(session, "medication", LABEL)
        original = ContextJournalEntry(
            id=uuid4(),
            kind="medication",
            answer="value",
            event_at=event_at,
            event_precision="approximate",
            timezone="UTC",
            utc_offset_minutes=0,
            entered_at=entered_at - timedelta(days=1),
        )
        session.add(original)
        await session.flush()
        session.add_all(
            [
                ContextJournalEntry(
                    id=uuid4(),
                    kind="medication",
                    answer="value",
                    event_at=event_at,
                    event_precision="exact",
                    timezone="Pacific/Honolulu",
                    utc_offset_minutes=-600,
                    entered_at=entered_at,
                    label_id=label.id,
                    supersedes_id=original.id,
                ),
                ContextJournalEntry(
                    id=uuid4(),
                    kind="feeling_ill",
                    answer="value",
                    event_precision="exact",
                    timezone="UTC",
                    utc_offset_minutes=0,
                    window_start=event_at - timedelta(days=3),
                    window_end=event_at,
                    entered_at=entered_at,
                ),
            ]
        )

    chat, socket, bridge = await started(sessions)
    october = QUERY | {"start_date": "2026-10-25", "end_date": "2026-10-25"}
    result, success = await tool(chat, bridge, october)
    assert success
    assert wire_fields(result) == documented_journal_fields
    (medication,) = [entry for entry in result["entries"] if entry["kind"] == "medication"]
    assert medication["entered_at"] == entered_at.isoformat()
    assert medication["entry_timezone"] == "Pacific/Honolulu"
    assert medication["utc_offset_minutes"] == -600
    assert medication["label"] == LABEL and medication["corrected"] is True
    call = receipts(socket)[-1]["calls"][0]
    assert call["counts"]["context_entries"] == 2
    assert call["requested"] == {"first": "2026-10-25", "last": "2026-10-25"}
    assert call["data_dates"] == {"first": "2026-10-22", "last": "2026-12-04"}
    assert call["source_timezones"] == ["Pacific/Honolulu", "UTC"]
    assert call["timezone"] == "Europe/Brussels"
    assert LABEL not in json.dumps(call)
    await complete(chat)
