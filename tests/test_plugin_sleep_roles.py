"""SDK sleep roles follow the same selected sessions and wake days as the dashboard."""

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import count
from uuid import UUID

import pytest
import time_machine
from apple_norm_records import sleep as apple_sleep
from derived_records import PHONE, sleep, store
from sqlalchemy import event, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from support import metric_runtime
from support.metric_runtime import OWNER, legacy, make_host, register
from support.plugin_inprocess_worker_peer import FakeHost
from support.selection_oracle import KeyedOracle
from test_apple_readers import ingest
from test_host_health_read import DAY, at, google_raw_id, host_read, settings
from test_plugin_health_composition import http
from test_plugin_health_wire import REF, WINDOW, as_coverage, evidence_id, ledger, page

from app.core import plugin_health_contract as health
from app.core import plugin_wire
from app.core.plugin_evidence_codec import encode_json, wire_data
from app.core.plugin_health_contract import (
    CivilWindow,
    HealthReadError,
    Selection,
    Sleep,
    decode_health,
    encode_health,
    evidence_for,
    session_id,
)
from app.core.plugin_metric_contract import input_manifest
from app.core.plugin_sdk_protocol import request_in, request_out, result_in, result_out
from app.core.plugin_sdk_schema import Op
from app.core.plugin_sdk_values import fields
from app.core.plugin_wire_values import WireError
from app.core.providers import GOOGLE, HEALTH_KIT
from app.models.sleep_choices import AUTO, CHOICE_TABLE, MAIN, SleepMainChoiceEvent
from app.models.state import RawHealthData
from app.plugin_health_context import _issue
from app.plugin_sdk_remote import _RemoteHealth
from app.plugin_sdk_remote_transport import Remote
from app.services.archive import SleepChoice, record_choice, storage
from app.services.dashboard_views.sleep_sessions import sleep_view
from app.services.operations.plugin_process_watch import ChannelClosed
from app.services.readers import DashboardQuery
from plugin_testkit.healthos_plugin_testkit.health import SyntheticHealth

METHOD = "google/sleep/estimate/1"


async def _choice(sessions, start, end, action, *, source="FITBIT"):
    async with sessions.begin() as session:
        await record_choice(
            session,
            choice=SleepChoice(
                GOOGLE, source, METHOD, start.astimezone(UTC), end.astimezone(UTC), action
            ),
        )


async def _dashboard(sessions, query):
    async with sessions() as session:
        return (await sleep_view(session, query=query, settings=settings(apple=False)))["days"]


def _assert_dashboard_rows(days, rows):
    assert {row["wake_date"] for row in rows} <= {day["date"] for day in days}
    for day in days:
        sdk = [row for row in rows if row["wake_date"] == day["date"]]
        assert sum(row["role"] == "main" for row in sdk) <= 1
        assert all(row["main_by"] == day["main_by"] for row in sdk)
        assert Counter(
            (row["start"], row["end"], row["method_version"], row["value"], row["role"])
            for row in sdk
        ) == Counter(
            (row["start"], row["end"], row["method_version"], row["asleep_seconds"], row["role"])
            for row in day["sessions"]
        )


async def test_rule_user_auto_and_stale_match_dashboard(sessions, tmp_path):
    query = DashboardQuery(date(2026, 3, 29), 2, "Europe/Paris")
    window = CivilWindow("2026-03-28", "2026-03-30", query.timezone)
    long = tuple(map(datetime.fromisoformat, ("2026-03-29T01:00+01:00", "2026-03-29T07:00+02:00")))
    nap = tuple(map(datetime.fromisoformat, ("2026-03-28T23:45+01:00", "2026-03-29T00:45+01:00")))
    platform = "Synthetic Platform"
    await store(
        sessions,
        "sleep",
        sleep("dst", *long, source={"platform": platform}),
        sleep("early-local", *nap, source={"platform": platform}),
        sleep(
            "preceding-day",
            datetime(2026, 3, 28, 11, tzinfo=UTC),
            datetime(2026, 3, 28, 15, tzinfo=UTC),
            source={"platform": platform},
        ),
    )
    host = make_host(sessions, tmp_path)

    async def get(call):
        response = await call.health.sleep_sessions(window=window, include_roles=True)
        return wire_data(response)

    async def metric(_call, _window):
        return legacy(0)

    register(
        host,
        metric,
        extensions=("routes",),
        configure=lambda ctx: ctx.routes.add("GET", "/sleep", get),
    )
    with time_machine.travel(datetime(2026, 3, 31, tzinfo=UTC), tick=False):
        async with http(host) as api:
            baseline = None
            for action, choice_end, expected, stale in (
                (None, nap[1], "rule", False),
                (MAIN, nap[1], "user", False),
                (AUTO, nap[1], "rule", False),
                (MAIN, nap[1] + timedelta(minutes=5), "rule", True),
            ):
                if action:
                    await _choice(sessions, nap[0], choice_end, action, source=platform.upper())
                reply = await api.get(f"/api/plugins/{OWNER}/sleep")
                assert reply.status_code == 200
                rows = reply.json()["rows"]
                days = await _dashboard(sessions, query)
                assert (days[0]["main_by"], days[0]["choice_stale"]) == (expected, stale)
                assert days[1]["main_by"] == "rule"
                _assert_dashboard_rows(days, rows)
                assert all(row["selected"]["source"].startswith("OTHER.") for row in rows)
                stable = [
                    {
                        key: value
                        for key, value in row.items()
                        if key not in {"role", "main_by", "ref"}
                    }
                    for row in rows
                ]
                if baseline is None:
                    baseline = stable
                assert stable == baseline


async def test_roles_match_when_the_clock_rolls_back_across_midnight(sessions):
    from app.services.umay.codex_health import read_health

    day = date(2006, 10, 29)
    query = DashboardQuery(day, 2, "Canada/Newfoundland")
    utc_day = datetime(2006, 10, 29, tzinfo=UTC)
    before_midnight = (utc_day + timedelta(minutes=153), utc_day + timedelta(hours=3))
    after_midnight = (utc_day + timedelta(hours=5), utc_day + timedelta(hours=6))
    await store(
        sessions,
        "sleep",
        sleep("previous-long", utc_day - timedelta(hours=8), utc_day - timedelta(hours=3)),
        sleep("next-long", utc_day - timedelta(hours=2), utc_day + timedelta(minutes=150)),
        sleep("previous-nap", *before_midnight),
        sleep("next-nap", *after_midnight),
    )
    args = {
        "action": "sleep",
        "start_date": str(day - timedelta(days=1)),
        "end_date": str(day),
        "timezone": query.timezone,
        "limit": 1,
    }
    selected = args | {"basis": "selected"}
    reader_settings = settings(apple=False)

    async def read_sleep(arguments):
        return await read_health(sessions, arguments, settings=reader_settings)

    await _choice(sessions, utc_day - timedelta(hours=8), utc_day - timedelta(hours=3), MAIN)
    await _choice(sessions, *after_midnight, MAIN)
    legacy = await read_sleep(args)
    legacy_next = args | {"cursor": legacy["next_cursor"]}
    legacy_second = await read_sleep(legacy_next)
    first = await read_sleep(selected)
    continuation = selected | {"cursor": first["next_cursor"]}
    assert (await read_sleep(continuation))["summaries"][0]["main_by"] == "user"
    await _choice(sessions, *before_midnight, MAIN)

    board = await _dashboard(sessions, query)
    sdk, _ = await host_read(
        sessions,
        "sleep_sessions",
        first=day - timedelta(days=1),
        until=day + timedelta(days=1),
        zone=query.timezone,
        include_roles=True,
    )
    assert [item["main_by"] for item in board] == ["user", "user"]
    _assert_dashboard_rows(board, sdk["rows"])

    assert json.dumps(await read_sleep(args)) == json.dumps(legacy)
    assert json.dumps(await read_sleep(legacy_next)) == json.dumps(legacy_second)
    assert (await read_sleep(continuation))["code"] == "stale_cursor"
    page = await read_sleep(selected)
    earlier, later = board[::-1]
    chosen = page["summaries"][0]
    assert chosen["main_by"] == "user"
    assert chosen["asleep_seconds"] == 1620
    assert chosen["total_seconds"] == earlier["total_seconds"] == 19620
    keyed = KeyedOracle(reader_settings)  # P07/P08: the SDK keeps plain session ids
    assert {row["session_id"]: row["role"] for row in chosen["sessions"]} == {
        keyed.session(row["session_id"]): row["role"]
        for row in sdk["rows"]
        if row["wake_date"] == earlier["date"]
    }
    following = await read_sleep(selected | {"cursor": page["next_cursor"]})
    assert following["summaries"][0]["total_seconds"] == later["total_seconds"]


async def test_no_main_duplicate_and_daytime_match(sessions, monkeypatch):
    original = storage._raw_row
    distinct_ids = {"short-only": 3, "daytime-a": 1, "daytime-b": 2}

    def raw_row(*args):
        row = original(*args)
        name = row["google_data_point_id"].rsplit("/", 1)[-1]
        return row | {"id": UUID(int=distinct_ids[name])}

    monkeypatch.setattr(storage, "_raw_row", raw_row)
    before = timedelta(days=1)
    await store(
        sessions,
        "sleep",
        sleep("short-only", at(10) - before, at(12) - before),
        sleep("daytime-b", at(9), at(14)),
        sleep("daytime-a", at(9), at(14)),
    )
    await _choice(sessions, at(9), at(14), MAIN)
    board = await _dashboard(sessions, DashboardQuery(DAY, 2, "UTC"))
    sdk, _ = await host_read(
        sessions, "sleep_sessions", first=DAY - before, until=DAY + before, include_roles=True
    )
    _assert_dashboard_rows(board, sdk["rows"])
    collision, short = board
    assert collision["choice_stale"] and collision["main_by"] == "rule"
    assert [row["unchoosable_reason"] for row in collision["sessions"]] == ["duplicate_key"] * 2
    assert short["main_by"] is None
    short_row = sdk["rows"][0]
    assert (short_row["role"], short_row["main_by"]) == ("additional", None)
    assert len({row["session_id"] for row in sdk["rows"]}) == 3
    [main] = [row for row in sdk["rows"] if row["role"] == "main"]
    async with sessions() as reader:
        winning_record = await reader.scalar(
            select(RawHealthData).where(RawHealthData.id == UUID(int=1))
        )
    assert main["evidence"]["ids"] == (google_raw_id(winning_record),)


def _sleep_page():
    row = Sleep(
        "",
        "2042-01-06T09:00:00.000000Z",
        "2042-01-06T14:00:00.000000Z",
        WINDOW.first,
        Selection("FITBIT", GOOGLE),
        18000.0,
        "s",
        "estimated_asleep_duration",
        METHOD,
        ("awake_unknown",),
        None,
        evidence_for((evidence_id(1, "google"),)),
        REF,
    )
    return page(metric="sleep_sessions", rows=(replace(row, session_id=session_id(row)),))


def _apple_sleep_page(witness_count, row_count):
    response = _sleep_page()
    rows = []
    for i in range(256):
        evidence = evidence_for(
            f"raw.apple.{i * witness_count + j + 1}." + "e" * 64 for j in range(witness_count)
        )
        row = replace(
            response.rows[0],
            selected=Selection("HEALTH_KIT", "APPLE"),
            method_version="apple/sleep/stages/1",
            evidence=evidence,
        )
        rows.append(replace(row, session_id=session_id(row)))
    rows.sort(key=lambda row: row.session_id)
    return replace(response, rows=tuple(rows[:row_count]))


@pytest.fixture
def stable_receipt_refs(monkeypatch):
    tokens = count()
    monkeypatch.setattr(health, "token_hex", lambda length: f"{next(tokens):0{2 * length}x}")


def _legacy_snapshot(book, issued):
    op = Op.HEALTH_COVERAGE if isinstance(issued, health.CoverageRead) else Op.HEALTH_SLEEP
    args = {"metric": "sleep_sessions"}
    document = result_out(op, issued, args)
    assert result_in(op, document, args) == issued
    wire = encode_json(document)
    receipt, index = book.lookup(issued.ref, invocation=book.invocation)
    assert index is None
    return (
        len(wire),
        sha256(wire).hexdigest(),
        sha256(encode_json(receipt.members)).hexdigest(),
        sha256(encode_json(receipt.evidence_ids)).hexdigest(),
        input_manifest(receipt.members).digest,
        book._remaining,
    )


async def _legacy_one_row(sessions):
    await ingest(sessions, apple_sleep("AsleepCore", at(8), at(13)))
    data, trace = await host_read(sessions, "sleep_sessions")
    book = ledger(CivilWindow(**data["window"]))
    issued = _issue(book, data, trace)
    assert len(issued.rows) == 1
    return _legacy_snapshot(book, issued)


def _legacy_near_limit():
    book = ledger()
    return _legacy_snapshot(book, book.issue(_apple_sleep_page(9, 201)))


def _legacy_coverage_repeats():
    book = ledger()
    source = _apple_sleep_page(20, 148)
    response = as_coverage(source)
    for _ in range(29):
        issued = book.issue(response, rows=source.rows)
    assert book.failure is None
    return _legacy_snapshot(book, issued)


@pytest.mark.usefixtures("stable_receipt_refs")
async def test_legacy_sleep_wire_members_and_budget_match_parent(sessions):
    # Bytes, wire/member/witness/manifest digests and remaining ledger bytes from before the change.
    assert await _legacy_one_row(sessions) == (
        1308,
        "ee4839d5f19c10e5184b87c3e5179f2a95170ef2ec998a14dd30f1432c3bb1cc",
        "a1a930ff09dd2cf8c2b7fc18c20024ea216aae5bd7616a796367c1f934ce328a",
        "17ce2c55772578dffd7547f2b196e27643f168ac262419066eea2f1b663d0256",
        "ab03260624510bcdb6f4de5482554f6931a1bdf0018d8486729c5ed5746160a0",
        16_775_828,
    )


@pytest.mark.usefixtures("stable_receipt_refs")
def test_legacy_near_limit_page_and_receipts_match_parent():
    assert _legacy_near_limit() == (
        261_269,
        "24ca2d1bda8d13633fe759dc55e04cc8414182f74fc545c21d8c1841b7788eaf",
        "c567600ad04fb1e4798a76704782b4a060e54a29367ecd880bf1cb355219d700",
        "460817918e7c09b85eee5767486b25d0564f59269e75153db13907b550c68135",
        "91192462387c02ceb93106d21a11d6e356410e84061baf6ab9a2cebbb29c182d",
        16_366_682,
    )


@pytest.mark.usefixtures("stable_receipt_refs")
def test_legacy_29_coverage_reads_and_receipts_match_parent():
    assert _legacy_coverage_repeats() == (
        6_173,
        "3916fe2b46c78464e8f792b2f61f9420bdb53770323c2037404a085613ce1e19",
        "f394c4266a98318a20fee7d545a051e8bd84fdaee90ed8581178e860d1bf943d",
        "61d6ba7f1d80ac8362f1268addefe5ffd8237f76a6198d0fd9955b7aa57257a4",
        "768321a9c6343b72f7994f4e8866b541208764b4e92bb5537f8ea5f1317832ce",
        56_106,
    )


def test_sleep_roles_flag_extends_only_the_sleep_request(monkeypatch):
    args = {"window": WINDOW, "contract_version": 1}
    wire = {"window": wire_data(WINDOW), "contract_version": 1}
    assert request_out(Op.HEALTH_SLEEP, args) == wire
    assert request_in(Op.HEALTH_SLEEP, wire) == args
    for flag in (True, False):
        flagged = {**args, "include_roles": flag}
        flagged_wire = {**wire, "include_roles": flag}
        assert request_out(Op.HEALTH_SLEEP, flagged) == flagged_wire
        assert request_in(Op.HEALTH_SLEEP, flagged_wire) == flagged
    for bad in (None, 1, "true"):
        with pytest.raises(WireError):
            request_in(Op.HEALTH_SLEEP, {**wire, "include_roles": bad})
        with pytest.raises(WireError):
            request_out(Op.HEALTH_SLEEP, {**args, "include_roles": bad})
    for op in (Op.HEALTH_DAILY, Op.HEALTH_COVERAGE):
        with pytest.raises(WireError):
            request_in(op, {**wire, "metric": "steps", "include_roles": True})
    callback = plugin_wire.callback_schema_signature()
    optional = callback["context_optional"]
    assert optional[6] == "read_source_url"
    previous_callback = {**callback, "context_optional": optional[:6] + optional[7:]}
    monkeypatch.setattr(plugin_wire, "callback_schema_signature", lambda: previous_callback)
    assert plugin_wire.contract_digest() == (
        "11bfa95fce6f8d0fbfb3cd5516ece76d1daada1cf6966d39a9b792fe4d977e2f"
    )


async def test_remote_sleep_roles_round_trip_through_host_codecs():
    basic = _sleep_page()
    [row] = basic.rows
    enriched = replace(basic, rows=(replace(row, role="additional", main_by=None),))
    host = FakeHost(lambda request: enriched if request.args.get("include_roles") else basic)
    remote = _RemoteHealth(Remote(host.call_scope("jobs", "callback", [], {})))
    assert await remote.sleep_sessions(window=WINDOW, include_roles=False) == basic
    assert await remote.sleep_sessions(window=WINDOW, include_roles=True) == enriched
    assert host.sent[0].args == {"window": WINDOW, "contract_version": 1}
    assert host.sent[1].args == {**host.sent[0].args, "include_roles": True}
    assert wire_data(enriched.rows[0])["main_by"] is None


async def test_remote_sleep_roles_surface_legacy_host_refusal_without_retry():
    host = FakeHost(lambda _: _sleep_page())
    seen = []
    refused = ChannelClosed()
    serve = host.serve

    async def legacy_host(kind, payload, handler):
        args = payload["args"]
        seen.append(args)
        try:
            fields(args, ("window", "contract_version"))
        except WireError:
            # The legacy channel closes on the request decoder's protocol error.
            raise refused from None
        return await serve(kind, payload, handler)

    host.serve = legacy_host
    remote = _RemoteHealth(Remote(host.call_scope("jobs", "callback", [], {})))
    assert await remote.sleep_sessions(window=WINDOW) == _sleep_page()
    with pytest.raises(ChannelClosed) as error:
        await remote.sleep_sessions(window=WINDOW, include_roles=True)
    assert error.value is refused
    assert seen == [
        {"window": wire_data(WINDOW), "contract_version": 1},
        {"window": wire_data(WINDOW), "contract_version": 1, "include_roles": True},
    ]


def test_old_sleep_wire_defaults_without_loosening_dto():
    response = _sleep_page()
    [original] = response.rows
    assert original.role is original.main_by is None
    assert decode_health(encode_health(response)) == response
    data = json.loads(encode_health(response))
    [row] = data["rows"]
    assert "role" not in row and "main_by" not in row
    assert decode_health(encode_json(data)) == response
    row["role"] = "additional"
    assert decode_health(encode_json(data)).rows == (replace(original, role="additional"),)
    del row["role"]
    row["main_by"] = "user"
    assert decode_health(encode_json(data)).rows == (replace(original, main_by="user"),)
    for key, value in (("role", "nap"), ("main_by", "auto"), ("main_by", False), ("extra", None)):
        with pytest.raises(HealthReadError, match="^unsupported_contract$"):
            decode_health(encode_json({**data, "rows": [{**row, key: value}]}))
    del row["assumptions"]
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(data))
    daily = wire_data(page())
    daily["rows"][0]["role"] = None
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(daily))


async def test_roles_change_receipts_and_preserve_ids_and_non_sleep_receipts():
    before = _sleep_page()
    [row] = before.rows
    after = replace(before, rows=(replace(row, role="main", main_by="user"),))
    assert session_id(after.rows[0]) == row.session_id

    book = ledger()

    def receipt(response):
        issued = book.issue(response)
        read, _ = book.lookup(issued.rows[0].ref, invocation=book.invocation)
        return read.members, read.evidence_ids, input_manifest(read.members)

    daily = receipt(page())
    members, witnesses, manifest = receipt(before)
    role_members, role_witnesses, role_manifest = receipt(after)
    assert role_witnesses == witnesses
    assert role_manifest.digest != manifest.digest
    assert tuple(replace(member, role=None, main_by=None) for member in role_members) == members
    assert receipt(page()) == daily

    fixture = SyntheticHealth()
    fixture.add(after)
    observer = fixture.bind(ledger(context="job").invocation, "read")
    unflagged = await observer.sleep_sessions(window=WINDOW)
    assert replace(unflagged.rows[0], ref=REF) == row
    delivered = await observer.sleep_sessions(window=WINDOW, include_roles=True)
    [selected] = delivered.rows
    assert replace(selected, ref=REF) == after.rows[0]
    assert decode_health(encode_health(delivered)) == delivered
    assert observer.ledger.lookup(selected.ref, invocation=observer.ledger.invocation) is None


def _receipt_digest_and_charge(book, response, remaining):
    receipt, index = book.lookup(response.ref, invocation=book.invocation)
    assert index is None
    return input_manifest(receipt.members).digest, remaining - book._remaining


async def _sleep_receipt_parity(sessions):
    fixture = SyntheticHealth()
    window = CivilWindow(DAY.isoformat(), (DAY + timedelta(days=1)).isoformat(), "UTC")
    host = ledger(window)
    kit = fixture.bind(host.invocation, "read")
    results = []
    for include_roles, coverage in ((True, False), (False, False), (False, True)):
        data, trace = await host_read(
            sessions, "sleep_sessions", include_roles=include_roles, coverage=coverage
        )
        host_remaining = host._remaining
        expected = _issue(host, data, trace)
        if include_roles:
            role_page = expected
            fixture.add(role_page)
        kit_remaining = kit.ledger._remaining
        if coverage:
            fixture.add(expected, rows=role_page.rows)
            actual = await kit.coverage("sleep_sessions", window=window)
        else:
            actual = await kit.sleep_sessions(window=window, include_roles=include_roles)
        receipt = _receipt_digest_and_charge(host, expected, host_remaining)
        assert _receipt_digest_and_charge(kit.ledger, actual, kit_remaining) == receipt
        results.append(receipt)
    return results


async def test_sleep_receipt_digest_and_charge_match_host_before_and_after_correction(sessions):
    nap = (at(10), at(11))
    await store(sessions, "sleep", sleep("long", at(2), at(7)), sleep("nap", *nap))

    roles, plain, coverage = await _sleep_receipt_parity(sessions)
    await _choice(sessions, *nap, MAIN)
    corrected_roles, corrected_plain, corrected_coverage = await _sleep_receipt_parity(sessions)

    assert corrected_roles[0] != roles[0]
    assert corrected_plain == plain
    assert corrected_coverage == coverage


async def test_corrected_main_sleep_republishes_metric_with_page_receipt(sessions, tmp_path):
    long = (metric_runtime.at(2), metric_runtime.at(7))
    nap = (metric_runtime.at(10), metric_runtime.at(11))
    await store(sessions, "sleep", sleep("long", *long), sleep("nap", *nap))
    host = make_host(sessions, tmp_path)

    async def compute(call, _window):
        page = await call.health.sleep_sessions(window=metric_runtime.WINDOW, include_roles=True)
        [main] = [row for row in page.rows if row.role == "main"]
        return call.metrics.result(value=main.value, inputs=(page.ref,), parameters={})

    register(host, compute)
    await metric_runtime.refresh(host)
    await _choice(sessions, *nap, MAIN)
    await metric_runtime.refresh(host)
    published = await metric_runtime.history(host)
    corrected, automatic = published.items
    assert (automatic.result_version, automatic.value) == (1, 18000)
    assert (corrected.result_version, corrected.value) == (2, 3600)
    assert corrected.input_digest != automatic.input_digest
    assert corrected.evidence == automatic.evidence
    assert {row.key for row in corrected.inputs.members} == {
        row.key for row in automatic.inputs.members
    }
    assert {(row.role, row.main_by) for row in automatic.inputs.members} == {
        ("main", "rule"),
        ("additional", "rule"),
    }
    assert {(row.role, row.main_by) for row in corrected.inputs.members} == {
        ("main", "user"),
        ("additional", "user"),
    }


async def test_choices_loaded_once_per_window(sessions, monkeypatch):
    start = DAY - timedelta(days=30)
    await store(
        sessions,
        "sleep",
        sleep("day-one", at(1) - timedelta(days=30), at(7) - timedelta(days=30)),
        sleep("day-thirty-one", at(9), at(14)),
        sleep("additional", at(16), at(17)),
        sleep("losing", at(16), at(17), source=PHONE),
    )
    async with sessions.begin() as writer:
        await writer.execute(
            insert(SleepMainChoiceEvent),
            [
                {
                    "provider": GOOGLE,
                    "source": "FITBIT",
                    "method": METHOD,
                    "start_time": at(1) - timedelta(days=30) if i % 2 else at(16),
                    "end_time": at(7) - timedelta(days=30) if i % 2 else at(17),
                    "action": AUTO if i % 4 < 2 else MAIN,
                }
                for i in range(4096)
            ],
        )
    await _choice(sessions, at(16), at(17), MAIN)
    stale_end = at(17) + timedelta(minutes=5)
    await _choice(sessions, at(16), stale_end, MAIN)
    await _choice(sessions, at(16), at(17), AUTO, source=HEALTH_KIT)
    engine = sessions.kw["bind"].sync_engine
    statements = []
    choice_rows = []
    scalars = AsyncSession.scalars

    async def count_choice_rows(self, statement, *args, **kwargs):
        result = await scalars(self, statement, *args, **kwargs)
        if CHOICE_TABLE in str(statement):
            rows = result.all()
            choice_rows.extend(rows)
            return rows
        return result

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    monkeypatch.setattr(AsyncSession, "scalars", count_choice_rows)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result, _ = await host_read(
            sessions,
            "sleep_sessions",
            first=start,
            until=DAY + timedelta(days=1),
            include_roles=True,
        )
        assert [(row["role"], row["main_by"]) for row in result["rows"]] == [
            ("main", "user"),
            ("main", "rule"),
            ("additional", "rule"),
        ]
        [choice_query] = [statement for statement in statements if CHOICE_TABLE in statement]
        assert ".end_time >= " in choice_query and ".end_time < " in choice_query
        assert len(choice_rows) == 2
        assert {row.source for row in choice_rows} == {"FITBIT"}
        assert {row.end_time.replace(tzinfo=UTC) for row in choice_rows} == {
            at(7) - timedelta(days=30),
            stale_end,
        }
        sleep_queries = [statement for statement in statements if statement != choice_query]
        statements.clear()
        legacy_page, _ = await host_read(
            sessions, "sleep_sessions", first=start, until=DAY + timedelta(days=1)
        )
        assert statements == sleep_queries
        assert all("role" not in row and "main_by" not in row for row in legacy_page["rows"])
        statements.clear()
        await host_read(
            sessions, "sleep_sessions", first=start, until=DAY + timedelta(days=1), coverage=True
        )
        assert statements == sleep_queries
        statements.clear()
        empty, _ = await host_read(
            sessions, "sleep_sessions", first=DAY + timedelta(days=1), include_roles=True
        )
        assert not empty["rows"] and all(CHOICE_TABLE not in statement for statement in statements)
        statements.clear()
        await host_read(sessions, "resting_bpm", first=start, until=DAY + timedelta(days=1))
        assert all(CHOICE_TABLE not in statement for statement in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
