"""The local command reads committed values through the core-only CLI composition."""

import asyncio
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support.metric_runtime import (
    KEY,
    LATE,
    METRIC,
    OWNER,
    REFERENCE,
    WINDOW,
    compute,
    legacy,
    make_host,
    record_measurement,
    refresh,
    register,
)
from typer.testing import CliRunner

from app.cli import main, plugin_host
from app.core.plugin_metric_contract import decode_history
from app.services.operations.metric_history_store import MetricHistoryStore

CLI = CliRunner()
COMMAND = ["plugin", "metric-history", OWNER, METRIC]
SECOND_KEY = "8e" * 32


@pytest.fixture
async def core_only(sessions, tmp_path, monkeypatch):
    host = make_host(sessions, tmp_path, safe=True)
    bound = sessions.kw["bind"]
    cli_engine, cli_sessions = bound, sessions
    if bound.dialect.name == "postgresql":
        # Each invocation has its own event loop. Asyncpg connections must stay on that loop.
        cli_engine = create_async_engine(bound.url, poolclass=NullPool, hide_parameters=True)
        cli_sessions = async_sessionmaker(cli_engine, expire_on_commit=False)
        async with cli_engine.connect():
            pass
    unavailable = Mock(side_effect=AssertionError("plugin loading must not run"))
    monkeypatch.setattr(plugin_host, "plugin_host", unavailable)
    monkeypatch.setattr(main, "SessionLocal", cli_sessions)
    monkeypatch.setattr(main, "get_settings", lambda: host.settings)
    try:
        yield cli_engine
        unavailable.assert_not_called()
    finally:
        if cli_engine is not bound:
            await cli_engine.dispose()


async def cli(*args):
    return await asyncio.to_thread(CLI.invoke, main.app, [*COMMAND, *args])


@pytest.mark.parametrize("detail", ["full", "summary"])
async def test_cli_exports_reader_origin_with_host_provenance(sessions, core_only, detail):
    from test_plugin_health_reader_evidence import VALUE, reader_day, reader_publication

    from app.core.plugin_evidence_codec import wire_data
    from app.core.plugin_sdk_protocol import Op, result_in, result_out

    store = MetricHistoryStore(sessions)
    await store.append(reader_publication())
    duplicate = await store.append(reader_publication(cutoff="2042-01-10T00:00:00.000000Z"))
    output = await cli("--format", "json", "--detail", detail)
    assert output.exit_code == 0 and not output.stderr
    page = decode_history(output.stdout, detail=detail)
    args = {"detail": detail}
    op = Op.METRICS_HISTORY
    assert result_in(op, result_out(op, page, args), args) == page
    [published] = page.items
    witness = reader_day()
    assert (published.id, published.result_version, published.value) == (duplicate.id, 1, VALUE)
    assert published.provenance == "host_read" and published.evidence == witness.evidence
    for read in published.selection:
        assert read.groups[0].selected == witness.selected
    coverage = next(read for read in published.selection if read.query == "coverage")
    assert coverage.selections[0].selected == witness.selected
    if detail == "full":
        [sample, missing] = sorted(published.inputs.members, key=lambda member: member.key)
        assert sample.selected == witness.selected and missing.selected is None
    else:
        assert not published.inputs.members and not published.inputs.complete
    ndjson = await cli("--limit", "1", "--format", "ndjson", "--detail", detail)
    assert ndjson.exit_code == 0 and not ndjson.stderr
    [line] = ndjson.stdout.splitlines()
    assert json.loads(line) == wire_data(published)


async def test_cli_reads_immutable_values_in_json_and_ndjson(sessions, tmp_path, core_only):
    host = make_host(sessions, tmp_path / "publisher")
    register(host, compute)
    await record_measurement(sessions)
    await refresh(host)
    await record_measurement(sessions, LATE)
    await refresh(host)
    await host.shutdown()
    seen = []

    def statement(_conn, _cursor, sql, _params, _ctx, _executemany):
        seen.append(sql)

    engine = core_only.sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    try:
        result = await cli(
            "--limit",
            "1",
            "--first",
            WINDOW.first,
            "--until",
            WINDOW.until,
            "--timezone",
            WINDOW.timezone,
        )
        assert result.exit_code == 0 and not result.stderr
        page = decode_history(result.stdout)
        [row] = page.items
        assert (row.value, row.result_version) == (LATE, 2)
        assert page.next_cursor == str(row.id)
        result = await cli("--cursor", page.next_cursor)
        assert result.exit_code == 0 and decode_history(result.stdout).items[0].value == REFERENCE
        result = await cli("--limit", "1", "--format", "ndjson")
        assert result.exit_code == 0 and not result.stderr
        documents = [json.loads(line) for line in result.stdout.splitlines()]
        assert [(item["value"], item["result_version"]) for item in documents] == [
            (LATE, 2),
            (REFERENCE, 1),
        ]
        assert "fixture-sentinel" not in result.stdout
    finally:
        event.remove(engine, "before_cursor_execute", statement)
    reads = [sql for sql in seen if sql.startswith("SELECT")]
    assert reads and all("plugin_metric_results" in sql for sql in reads)
    assert all(sql.startswith("SELECT") or sql == "SET TRANSACTION READ ONLY" for sql in seen)
    if engine.dialect.name == "postgresql":
        assert "SET TRANSACTION READ ONLY" in seen


async def test_cli_requires_explicit_owner_and_lists_only_owner_metadata(
    sessions, tmp_path, core_only
):
    host = make_host(sessions, tmp_path / "publisher")

    async def primary(_call, _window):
        return legacy(110.123)

    async def other(_call, _window):
        return legacy(220.456)

    register(host, primary)
    await refresh(host)
    host.registry.withdraw(OWNER)
    register(host, other, key=SECOND_KEY)
    await refresh(host)
    result = await cli()
    assert result.exit_code == 2 and result.stdout == ""
    assert result.stderr.splitlines() == [
        f"installed {KEY}",
        f"installed {SECOND_KEY}",
        "history_owner_required",
    ]
    result = await cli("--owner", KEY)
    assert result.exit_code == 0 and [i.value for i in decode_history(result.stdout).items] == [
        110.123
    ]
    result = await cli("--owner", SECOND_KEY)
    assert result.exit_code == 0 and [i.value for i in decode_history(result.stdout).items] == [
        220.456
    ]


@pytest.mark.parametrize(
    ("flags", "code"),
    [
        (["--first", "fixture-sentinel"], "invalid_window"),
        (["--owner", "fixture-sentinel"], "invalid_history_owner"),
        (["--cursor", "fixture-sentinel"], "invalid_cursor"),
        (["--limit", "fixture-sentinel"], "invalid_history_limit"),
        (["--format", "fixture-sentinel"], "invalid_history_format"),
        (["--detail", "fixture-sentinel"], "invalid_history_detail"),
    ],
)
async def test_invalid_cli_arguments_do_not_echo_values(core_only, flags, code):
    result = await cli(*flags)
    assert result.exit_code == 2 and not result.stdout and result.stderr == code + "\n"


async def test_empty_history_and_interrupted_stream(sessions, tmp_path, core_only, monkeypatch):
    result = await cli()
    assert result.exit_code == 0 and decode_history(result.stdout).items == ()
    assert (await cli("--format", "ndjson")).stdout == ""
    host = make_host(sessions, tmp_path / "publisher")

    async def metric(_call, _window):
        return legacy(0)

    register(host, metric)
    await refresh(host)
    await refresh(host)
    original = MetricHistoryStore.__init__

    def inject_failure(self, sessions):
        original(self, sessions)
        page = self.page

        async def interrupted(owner, metric, window, cursor, detail, limit):
            if cursor is not None:
                raise asyncio.CancelledError
            return await page(owner, metric, window, cursor, detail, limit)

        self.page = interrupted

    monkeypatch.setattr(MetricHistoryStore, "__init__", inject_failure)
    result = await cli("--limit", "1", "--format", "ndjson")
    assert result.exit_code == 1 and result.stderr == "plugin_command_interrupted\n"
    [line] = result.stdout.splitlines()
    assert json.loads(line)["result_version"] == 2


@pytest.mark.parametrize(
    ("first", "until", "zone"),
    [
        ("2004-01-01", "2004-02-02", "UTC"),
        ("2004-01-01", "2004-03-31", "UTC"),
        ("2004-09-01", "2004-11-30", "America/New_York"),
    ],
)
async def test_civil_metric_window_can_be_reloaded_by_sdk_and_cli(
    sessions, tmp_path, core_only, first, until, zone
):
    from support.metric_runtime import history

    from app.core.plugin_health_contract import CivilWindow

    host = make_host(sessions, tmp_path / "publisher")

    async def metric(_call, _window):
        return legacy(12)

    register(host, metric)
    window = CivilWindow(first, until, zone)
    async with host.runtime.admit(OWNER):
        await host.contexts.job(OWNER).metrics.refresh(METRIC, window=window)
    [saved] = (await history(host, window=window)).items
    result = await cli("--first", window.first, "--until", until, "--timezone", zone)
    assert result.exit_code == 0 and not result.stderr
    assert decode_history(result.stdout).items == (saved,)
    assert saved.value == 12


async def test_unknown_platform_is_redacted_from_health_history_and_ndjson(
    sessions, tmp_path, core_only, caplog
):
    from derived_records import store, summary
    from support.metric_runtime import DAY, RESTING, history

    from app.core.plugin_evidence_codec import canonical_digest, encode_json

    platform = "Synthetic fixture platform annotation"
    provider = {"platform": platform}
    host = make_host(sessions, tmp_path / "publisher")
    host.settings.source_precedence_health = f"{platform.upper()},FITBIT"
    await store(
        sessions,
        RESTING,
        summary(RESTING, "unknown-platform", DAY, provider, beatsPerMinute=REFERENCE),
    )
    register(host, compute)
    async with host.runtime.admit(OWNER):
        call = host.contexts.job(OWNER)
        reply = await call.health.daily("resting_bpm", window=WINDOW)
    identifier = "OTHER." + canonical_digest("source", platform)[:16]
    assert reply.rows[0].value == REFERENCE
    assert reply.rows[0].selected.source == identifier
    assert reply.rows[0].selected.provider == "GOOGLE"
    assert reply.policy.order == (
        "OTHER." + canonical_digest("source", platform.upper())[:16],
        "FITBIT",
    )
    assert platform.upper().encode() not in encode_json(reply)
    await refresh(host)
    [saved] = (await history(host)).items
    assert saved.selection[0].groups[0].selected.source == identifier
    result = await cli("--format", "ndjson")
    assert result.exit_code == 0 and not result.stderr and identifier in result.stdout
    assert platform.upper() not in result.stdout + caplog.text


@pytest.mark.parametrize("provider", ["GARMIN", "GOOGLE"])
@pytest.mark.parametrize(
    "metric,field,expected",
    [
        ("steps", "totalSteps", 12.375),
        ("spo2", "averageSpO2", 17.625),
    ],
)
async def test_selected_daily_witness_survives_publication_sdk_and_ndjson(
    sessions, tmp_path, core_only, metric, field, expected, provider, caplog
):
    from datetime import date

    from derived_records import steps, store, summary
    from sqlalchemy import select
    from support.metric_runtime import at
    from test_host_health_read import google_raw_id
    from test_host_health_steps_spo2 import OXYGEN, published

    from app.core import plugin_sdk as sdk
    from app.core.plugin_evidence_codec import canonical_digest, encode_json
    from app.models.state import RawHealthData

    host = make_host(sessions, tmp_path / "publisher")
    day = date.fromisoformat(WINDOW.first)
    platform = "Synthetic fixture source annotation"
    if provider == "GARMIN":
        async with sessions.begin() as session:
            raw_id = await published(session, metric, field, expected, day=day)
        branch = f"{metric}.{field}"
        source = provider
    else:
        source = "OTHER." + canonical_digest("source", platform)[:16]
        host.settings.source_precedence_health = f"{platform.upper()},FITBIT"
        device = {"platform": platform}
        if metric == "steps":
            expected = 12
            await store(sessions, "steps", steps("unknown", 12, at(1), source=device))
        else:
            await store(
                sessions,
                OXYGEN,
                summary(OXYGEN, "unknown", day, device, averagePercentage=expected),
            )
        async with sessions() as session:
            raw_id = google_raw_id((await session.scalars(select(RawHealthData))).one())
        branch = None

    async def measure(call, _window):
        with pytest.raises(sdk.HealthReadError, match="^unsupported_metric$"):
            await call.health.daily("oxygen_saturation", window=WINDOW)
        page = await call.health.daily(metric, window=WINDOW)
        coverage = await call.health.coverage(metric, window=WINDOW)
        [day] = page.rows
        assert day.value == expected and day.evidence == coverage.evidence
        assert coverage.selections[0].definition == day.definition
        assert (day.selected.provider, day.selected.source) == (provider, source)
        assert all(text.encode() not in encode_json(page) for text in (platform, platform.upper()))
        return call.metrics.result(value=day.value, inputs=(page.ref, coverage.ref), parameters={})

    register(host, measure)
    await refresh(host)
    async with host.runtime.admit(OWNER):
        [saved] = (await host.contexts.job(OWNER).metrics.history(METRIC, window=WINDOW)).items
    assert saved.value == expected and saved.evidence.ids == (raw_id,)
    [member] = saved.inputs.members
    assert member.metric == metric and member.validation_branch == branch
    assert member.selected.source == source
    cli_output = await cli("--format", "ndjson")
    assert cli_output.exit_code == 0 and not cli_output.stderr
    [line] = cli_output.stdout.splitlines()
    item = json.loads(line)
    assert item["inputs"]["members"][0]["evidence"]["ids"] == [raw_id]
    assert item["inputs"]["members"][0]["validation_branch"] == branch
    assert item["input_digest"] == saved.input_digest and item["value"] == expected
    assert platform.upper() not in cli_output.stdout + caplog.text


@pytest.mark.parametrize(("tail", "representable"), [(1, False), (2, True)])
async def test_selected_steps_outside_safe_integer_range_fail_in_daily_and_coverage(
    sessions, tmp_path, tail, representable
):
    from derived_records import steps, store
    from numeric_records import store_read_correction
    from support.metric_runtime import DAY, at
    from test_host_health_read import settings

    from app.core import plugin_sdk as sdk
    from app.services.dashboard_views import dashboard_data
    from app.services.readers import DashboardQuery

    host = make_host(sessions, tmp_path / "publisher")
    await store(sessions, "steps", steps("overflow-a", 1, at(1)), steps("overflow-b", 1, at(2)))
    await store_read_correction(
        sessions, "steps", steps("overflow-a", 2**53 + 2, at(1)), steps("overflow-b", tail, at(2))
    )
    async with sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), settings=settings(False)
        )
    value = board["days"][0]["steps"]
    assert type(value) is int and value == 2**53 + 2 + tail
    assert (int(float(value)) == value) is representable
    register(host, compute)
    async with host.runtime.admit(OWNER):
        call = host.contexts.job(OWNER)
        for read in (call.health.daily, call.health.coverage):
            with pytest.raises(sdk.HealthReadError, match="^read_context_unavailable$"):
                await read("steps", window=WINDOW)
