"""Synthetic golden frames for the explicit and unmarked archive contracts.

To regenerate, export the parent revision with git archive and put that tree and its tests
on PYTHONPATH. Set PYTHONHASHSEED=0 and run this file by absolute path with the
output JSON as its argument. Use the Garmin policy revision and --garmin-policy for the
Garmin cursor.
Normal tests load the checked-in digests and parent cursor bytes.

Intentional deltas since then (P12a): the two undated FIT descriptor cases (keyed file_id and
descriptor witness, no plain sha256). Putting the parent's descriptor values back into those
replies recovers every parent hash. Round 4: eight FIT exercise
cases (fit/records, typed, offset, descriptor, record_resume, envelope_spills, chunk_resume,
chunk_second), because a FIT workout's witness is keyed even when its body names no device and a
parent byte cursor of such a record is now stale; regenerating with only that decision switched
back (archive_pages._workout -> False) reproduces every fixture hash.

P07/P08: unmarked replies with selection evidence (daily and the interpretation actions) now
carry keyed member ids, digests and session ids and a keyed cursor snapshot. The fixture is not
regenerated: with HEALTHOS_GOLDEN_SELECTION=plain only that decision is switched back and every
fixture hash is reproduced (tests/test_umay_archive_pages.py::test_archive_frozen_parent_wire).

P12a round 13: the unmarked coverage reply names each Google source by its keyed label (in an
order that does not change with the key). With HEALTHOS_GOLDEN_SELECTION=plain that decision is
switched back too and the coverage hash is reproduced. With HEALTHOS_GOLDEN_COVERAGE_KEY=fixed
(round 14) coverage is keyed with a fixed test key instead, and that frame is pinned too.
"""

import asyncio
import hashlib
import itertools
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import time_machine
from derived_records import DAY, T0, sleep, steps, store, summary
from test_umay_archive_pages import EXTRA, INVENTORY, UNDATED, add_rows, archive_row, dated

from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.models.state import RawHealthData
from app.services.interpretation import health_interpretation
from app.services.umay import archive_cursor, codex_health, selection_witness
from support.fresh_archive import fresh_archive
from support.health_transfer import receipts, started, tool
from support.selection_oracle import KeyedOracle


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode()


async def probe(sessions, request, *, bodies=None):
    chat, browser, bridge = await started(sessions)
    reply, success = await tool(chat, bridge, request)
    frame = bridge.sent[-1]
    body = frame["result"]["contentItems"][0]["text"].encode()
    if bodies is not None:
        bodies.append(body)
    (receipt,) = receipts(browser)[-1]["calls"]
    return reply, {
        "success": success,
        "body": hashlib.sha256(body).hexdigest(),
        "frame": hashlib.sha256(encode(frame)).hexdigest(),
        "receipt": hashlib.sha256(encode(receipt)).hexdigest(),
    }


async def legacy_sample(sessions, request, *, bodies=None):
    reply, hashes = await probe(sessions, request, bodies=bodies)
    return hashes | {"cursor": reply.get("next_cursor"), "offset": reply.get("next_offset")}


# With HEALTHOS_GOLDEN_BODIES=<file>, the unmarked reply bodies are also written there, by key,
# so a test can check what changed inside a frame and not only that its digest moved. The
# printed digests are the same either way.
RECORDED: dict[str, str] = {}


async def _recorded(key, sessions, request, *, bodies=None):
    own = [] if bodies is None else bodies
    sample = await legacy_sample(sessions, request, bodies=own)
    RECORDED[key] = own[0].decode()
    return sample


def _fixed_coverage_key(query, settings):
    """Round 14: coverage keyed with a fixed invented key (not the process's development key)."""
    if query.action != "coverage":
        return None
    from app.core.archive_evidence import ArchiveEvidence
    from app.services.umay.archive_fit import device_keys

    return device_keys(ArchiveEvidence(hashlib.sha256(b"synthetic coverage key").digest())).node


# Round 3: HEALTHOS_GOLDEN_SELECTION=fixed-token keys the selection evidence with this invented
# test token instead of the per-process development key, so the keyed frames can be pinned exactly
# (tests/fixtures/archive_selection_keyed_wire.json).
FIXED_TEST_TOKEN = hashlib.sha256(b"synthetic P07/P08 keyed frame pin").hexdigest()
# Cursor and keyed-frame keys bind the database namespace (backend, host, port, database). The
# frozen frames were minted under the default one, so a DATABASE_URL in the environment (CI sets
# one for its PostgreSQL service) must not reach these settings.
FROZEN_DATABASE_URL = Settings.model_fields["database_url"].default


async def _check_p(sessions, request, hashes, body, settings):
    """Use a fresh chat for the same read with only the two new projections bypassed."""
    witness = selection_witness.SelectionWitness
    identity = staticmethod(lambda value: value)
    before = []
    with patch.object(witness, "input_size", identity), patch.object(witness, "choice", identity):
        old = await legacy_sample(sessions, request, bodies=before)
    assert {k: v for k, v in old.items() if k not in {"body", "frame"}} == {
        k: v for k, v in hashes.items() if k not in {"body", "frame"}
    }
    original = json.loads(before[0])
    oracle = KeyedOracle(settings)
    if request["action"] == "daily":
        (day,) = original["derived"]["days"]
        prior_size = day["result"]["input_bytes"]
        assert original["derived"]["detail"] == "full" and 0 < prior_size < 65536
        prior_main = day["result"]["sleep"]["main_session_key"]
        day["result"] = oracle.daily_disclosures(day["result"])
        current = day["result"]
        assert current["input_bytes"] == 65536
        assert [row["key"] for row in current["sleep"]["sessions"]] == [
            current["sleep"]["main_session_key"]
        ]
        print(
            f"daily: input bytes {prior_size} -> {current['input_bytes']}, "
            f"main and row {prior_main} -> {current['sleep']['main_session_key']}",
            file=sys.stderr,
        )
    else:
        (summary,) = original["summaries"]
        updated = oracle.selected_sleep_disclosures(summary)
        assert [row["session_key"] for row in updated["sessions"]] == [updated["main_session_key"]]
        original["summaries"][0] = updated
        print(
            f"sleep_selected: main and row {summary['main_session_key']} -> "
            f"{updated['main_session_key']}",
            file=sys.stderr,
        )
    assert encode(original) == body


async def unmarked_frames():
    token = os.environ.get("HEALTHOS_GOLDEN_SELECTION") == "fixed-token"
    settings = Settings(
        _env_file=None,
        app_env="test",
        healthos_sources="google",
        database_url=FROZEN_DATABASE_URL,
        **({"app_ui_token": FIXED_TEST_TOKEN} if token else {}),
    )
    index = iter(range(1, 200))
    read_inputs = health_interpretation.load_inputs

    async def fixed_inputs(*args, **kwargs):
        result = await read_inputs(*args, **kwargs)
        result.fingerprint = "fixture-input-state"
        return result

    output = {}
    plain = os.environ.get("HEALTHOS_GOLDEN_SELECTION") == "plain"
    pre_p = os.environ.get("HEALTHOS_GOLDEN_PRE_P") == "1"
    compare_p = token and not pre_p
    witness = selection_witness.SelectionWitness
    identity = staticmethod(lambda value: value)
    with (
        patch.object(witness, "member", identity) if plain else patch.dict({}),
        patch.object(witness, "digest", identity) if plain else patch.dict({}),
        patch.object(witness, "session", identity) if plain else patch.dict({}),
        patch.object(witness, "input_size", identity) if plain or pre_p else patch.dict({}),
        patch.object(witness, "choice", identity) if plain or pre_p else patch.dict({}),
        patch.object(
            health_interpretation.CursorBinding,
            "snapshot",
            lambda self, state: health_interpretation.payload_hash(state),
        )
        if plain
        else patch.dict({}),
        # P12a round 13: coverage's source labels are keyed; switched back, plain.
        patch.object(codex_health, "_coverage_key", lambda *_: None) if plain else patch.dict({}),
        # Round 14: or keyed with a fixed test key, so the shipped coverage frame can be pinned.
        patch.object(codex_health, "_coverage_key", _fixed_coverage_key)
        if os.environ.get("HEALTHOS_GOLDEN_COVERAGE_KEY") == "fixed"
        else patch.dict({}),
        time_machine.travel(datetime(2026, 12, 8, 12, tzinfo=UTC), tick=False),
        patch.object(codex_health, "get_settings", lambda: settings),
        patch.object(RawHealthData.__table__.c.id.default, "arg", lambda _: UUID(int=next(index))),
        patch.object(health_interpretation, "load_inputs", fixed_inputs),
    ):
        async with fresh_archive() as sessions:
            await store(
                sessions, "steps", steps("first"), steps("second", start=T0 + timedelta(hours=4))
            )
            await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=6)))
            await store(
                sessions,
                "daily-oxygen-saturation",
                summary(
                    "daily-oxygen-saturation", "a", DAY, averagePercentage=94, measurementMethod="A"
                ),
                summary(
                    "daily-oxygen-saturation", "b", DAY, averagePercentage=96, measurementMethod="B"
                ),
            )
            window = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
            records = {
                "action": "records",
                **window,
                "data_type": "steps",
                "limit": 1,
                "cursor": "ignored",
            }
            output["inventory"] = await legacy_sample(sessions, {"action": "inventory"})
            output["inventory_ignored_fields"] = await legacy_sample(
                sessions,
                {"action": "inventory", **window, "offset": 4, "limit": 1, "cursor": "ignored"},
            )
            output["records"] = await legacy_sample(sessions, records)
            await store(sessions, "steps", steps("insert", start=T0 + timedelta(hours=2)))
            output["records_resume_after_insert"] = await legacy_sample(
                sessions, dict(records, offset=output["records"]["offset"])
            )
            assert (
                output["records"]["offset"] == 1
                and output["records_resume_after_insert"]["offset"] == 2
            )
            for action in (
                "daily",
                "coverage",
                "devices",
                "context_journal",
                "sleep",
                "intraday",
                "sessions",
                "physiology",
                "longitudinal",
            ):
                request = {"action": action, **window}
                bodies = [] if compare_p and action == "daily" else None
                output[action] = await _recorded(action, sessions, request, bodies=bodies)
                if bodies is not None:
                    await _check_p(sessions, request, output[action], bodies[0], settings)
            request = {"action": "sleep", "basis": "selected", **window}
            bodies = [] if compare_p else None
            output["sleep_selected"] = await legacy_sample(sessions, request, bodies=bodies)
            if bodies is not None:
                await _check_p(sessions, request, output["sleep_selected"], bodies[0], settings)
            output["sleep_selected_refusal"] = await legacy_sample(
                sessions,
                {"action": "sleep", "basis": "selected", "other_metric": "steps", **window},
            )
            for action in ("analyze", "baseline", "relationship"):
                variables = {"metric": "spo2", "limit": 1, "lookback_days": 14}
                if action == "relationship":
                    variables["other_metric"] = "spo2"
                request = {"action": action, **window, **variables}
                output[action] = await legacy_sample(sessions, request)
                cursor = output[action]["cursor"]
                assert cursor
                output[f"{action}_resume"] = await _recorded(
                    f"{action}_resume", sessions, dict(request, cursor=cursor)
                )
            output["records_invalid"] = await legacy_sample(
                sessions, {"action": "records", **window}
            )
    return output


async def channel(sessions, provider, target, save, parent):
    inv = dict(INVENTORY, provider=provider, limit=1)
    records = dated(provider=provider, limit=1)
    typed = dict(records, data_type=target)
    undated = dict(UNDATED, provider=provider)
    inventory = await save(sessions, "inventory", inv)
    row = await save(sessions, "records", records)
    for name, request in (
        ("typed_inventory", dict(inv, data_type=target)),
        ("typed", typed),
        ("offset", dict(records, offset=1)),
        ("empty", dict(typed, data_type="synthetic-empty")),
        ("undated", undated),
        ("undated_typed", dict(undated, data_type=FIT_FILE.name if provider == "fit" else EXTRA)),
        ("invalid_offset", dict(records, offset=-1)),
        ("invalid_cursor", dict(typed, cursor="invalid")),
        ("invalid_shape", dict(typed, limit=True)),
    ):
        await save(sessions, name, request)
    for name, request, position in (
        ("inventory_resume", inv, inventory["next_cursor"]),
        ("record_resume", records, row["next_cursor"]),
        ("query_mismatch", dict(records, timezone="Europe/Paris"), row["next_cursor"]),
    ):
        key = (provider, name)
        if parent:
            position = parent.get(key, position)
        await save(sessions, name, dict(request, cursor=position), position)
    huge = await save(sessions, "descriptor", typed)
    position = huge["records"][0]["payload"]["chunk_cursor"]
    if not position:
        raise AssertionError(f"{provider}/descriptor must carry a chunk cursor")
    for name in ("chunk_resume", "chunk_second"):
        if parent:
            position = parent[provider, name]
        piece = await save(sessions, name, dict(typed, cursor=position), position)
        position = _resumed(piece, provider, name, parent)


# The one expected refusal: a parent byte cursor of a FIT workout, whose witness is now keyed
# (P12a round 4), answers exactly this on both steps of the frozen walk.
FROZEN_FIT_REFUSAL = {
    "archive_protocol": "bounded/1",
    "error": "archive_page_refused",
    "code": "stale_cursor",
}


def _resumed(piece, provider, name, parent):
    """The next byte cursor after a resumption reply, which must be a json_chunk (continuing
    after chunk_resume) or, on a frozen FIT resumption, exactly the expected refusal."""
    if parent and provider == "fit":
        if piece != FROZEN_FIT_REFUSAL:
            raise AssertionError(f"{provider}/{name} must be the frozen FIT refusal")
        return None
    records = piece.get("records")
    if not isinstance(records, list) or len(records) != 1:
        raise AssertionError(f"unexpected {provider}/{name} reply: {piece.get('code')}")
    (item,) = records
    if item.get("representation") != "json_chunk":
        raise AssertionError(f"{provider}/{name} must be a json_chunk")
    following = item["payload"].get("chunk_cursor")
    if name == "chunk_resume" and not following:
        raise AssertionError(f"{provider}/{name} must continue")
    return following


async def boundary(sessions, provider, save):
    data_type = FIT_HEART_RATE.name if provider == "fit" else "synthetic-envelope"
    request = dated(provider=provider, data_type=data_type)
    row = archive_row(100 if provider == "fit" else 101, {"s": ""}, data_type=data_type)
    await add_rows(sessions, row)
    initial, _ = await probe(sessions, request)
    width = 65_536 - len(encode(initial))
    for label, amount in (("envelope_fits", width), ("envelope_spills", width + 1)):
        amended = archive_row(row.id.int, {"s": "x" * amount})
        async with sessions.begin() as writer:
            stored = await writer.get(RawHealthData, row.id)
            stored.raw_json = amended.raw_json
            stored.payload_hash = amended.payload_hash
        reply = await save(sessions, label, request)
        (entry,) = reply["records"]
        if label == "envelope_fits":
            assert entry["representation"] == "raw" and len(encode(reply)) == 65_536
        else:
            assert entry["representation"] == "json_descriptor"


async def scoped_frames(parent):
    key_material = hashlib.sha256(b"P10 isolated synthetic cursor comparison").hexdigest()
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_ui_token=key_material,
        database_url=FROZEN_DATABASE_URL,
    )
    counter = itertools.count()
    nonce = SimpleNamespace(urandom=lambda n: next(counter).to_bytes(n, "big"), getpid=os.getpid)
    output = {"cases": {}, "resumptions": {}}
    with time_machine.travel("2026-12-08T12:00:00Z", tick=False):
        with (
            patch.object(archive_cursor, "os", nonce),
            patch.object(codex_health, "get_settings", lambda: settings),
        ):
            async with fresh_archive() as sessions:
                huge = {"text": "€𐐷\n" * 12_000}
                fit_digest = hashlib.sha256(b"synthetic fit").hexdigest()
                await add_rows(
                    sessions,
                    archive_row(1, huge),
                    archive_row(2, {"value": 0}),
                    archive_row(3, {"value": None}, source_start_time=None),
                    archive_row(7, {"value": 8}, data_type="zz-synthetic-extra"),
                    archive_row(4, huge, data_type=FIT_EXERCISE.name),
                    archive_row(5, {"value": 3}, data_type=FIT_EXERCISE.name),
                    archive_row(
                        6,
                        {
                            "name": f"garmin-fit:file:{fit_digest}",
                            FIT_FILE.json_key: {"sha256": fit_digest, "parserVersion": 1},
                        },
                        data_type=FIT_FILE.name,
                        source_start_time=None,
                    ),
                )
                for provider, target in (("google", EXTRA), ("fit", FIT_EXERCISE.name)):

                    async def save(sessions, name, request, original=None, provider=provider):
                        reply, case = await probe(sessions, request)
                        output["cases"][f"{provider}/{name}"] = case
                        if original:
                            output["resumptions"][f"{provider}/{name}"] = original
                        return reply

                    await channel(sessions, provider, target, save, parent)
                    await boundary(sessions, provider, save)
    return output


async def frozen_frames(parent):
    scoped = await scoped_frames({tuple(k.split("/")): v for k, v in parent.items()})
    return {"unmarked": await unmarked_frames(), **scoped}


async def garmin_policy_frames(parent_cursor=None, *, open_archive=fresh_archive):
    from test_umay_archive_pages import direct_garmin

    settings = Settings(
        _env_file=None,
        app_env="test",
        app_ui_token=hashlib.sha256(b"synthetic Garmin policy frames").hexdigest(),
        database_url=FROZEN_DATABASE_URL,
    )
    counter = itertools.count()
    nonce = SimpleNamespace(urandom=lambda n: next(counter).to_bytes(n, "big"), getpid=os.getpid)
    with (
        time_machine.travel("2026-12-08T12:00:00Z", tick=False),
        patch.object(archive_cursor, "os", nonce),
        patch.object(codex_health, "get_settings", lambda: settings),
    ):
        async with open_archive() as sessions:
            data = {"notes": "€" * 24_000, "ownerId": "invented-owner-for-cursor"}
            inline = {"steps": 4, "ownerDisplayName": "invented-name"}
            await add_rows(
                sessions,
                direct_garmin(55, "steps", str(DAY), data),
                direct_garmin(56, "stress", str(DAY), inline),
            )
            request = dated(provider="garmin")
            page, hashes = await probe(sessions, request)
            rows = {entry["data_type"]: entry for entry in page["records"]}
            descriptor = rows["steps"]
            cursor = descriptor["payload"]["chunk_cursor"]
            chunk, chunk_hashes = await probe(sessions, dict(request, cursor=cursor))
            replay, replay_hashes = await probe(
                sessions, dict(request, cursor=parent_cursor or cursor)
            )
    return {
        "cursor": cursor,
        "page_hashes": hashes,
        "chunk_hashes": chunk_hashes,
        "replay_hashes": replay_hashes,
        "inline": rows["stress"],
        "evidence_id": descriptor["evidence_id"],
        "total": descriptor["payload"]["total_bytes"],
        "digest": descriptor["payload"]["content_sha256"],
        "policy": [
            rows["stress"].get("payload_policy"),
            descriptor.get("payload_policy"),
            chunk["records"][0].get("payload_policy"),
        ],
        "replay": replay.get("code", "success"),
    }


if __name__ == "__main__":
    import conftest  # noqa: F401  (registers the test dialect)

    if "--garmin-policy" in sys.argv:
        cursor = json.loads(Path(sys.argv[3]).read_text())["cursor"] if len(sys.argv) > 3 else None
        output = asyncio.run(garmin_policy_frames(cursor))
    else:
        parent = (
            json.loads(Path(sys.argv[2]).read_text())["resumptions"] if len(sys.argv) > 2 else {}
        )
        output = asyncio.run(frozen_frames(parent))
        print(
            f"{len(output['unmarked'])} unmarked, {len(output['cases'])} scoped, "
            f"{len(output['resumptions'])} parent resumptions",
            file=sys.stderr,
        )
        if os.environ.get("HEALTHOS_GOLDEN_BODIES"):
            Path(os.environ["HEALTHOS_GOLDEN_BODIES"]).write_text(json.dumps(RECORDED))
    serialized = json.dumps(output, indent=2, sort_keys=True) + "\n"
    if sys.argv[1] == "-":
        sys.stdout.write(serialized)
    else:
        Path(sys.argv[1]).write_text(serialized)
