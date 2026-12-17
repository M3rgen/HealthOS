"""The flat Apple commands use the same settings, archive and status as HTTP."""

import asyncio
import hashlib
import json
import stat
from unittest.mock import Mock

import pytest
from cli_records import cli_database as cli_database
from sqlalchemy import select, text
from support.apple_import import HEAD, PRIVATE_ROUTE, TAIL, count, xml, zipped
from support.apple_receiver import AUTH, UI_TOKEN, build, client, payload
from typer.testing import CliRunner

from app.cli import main as cli
from app.core.config import Settings
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.models.health import Steps
from app.services.providers.apple_import import apple_ownership

RUNNER = CliRunner()


@pytest.fixture
def select_source(monkeypatch):
    def select(selection="apple", **limits):
        settings = Settings(_env_file=None, app_env="test", healthos_sources=selection, **limits)
        monkeypatch.setattr(cli, "get_settings", lambda: settings)

    return select


def test_token_file_is_private_exclusive_and_never_printed(select_source, tmp_path):
    target = tmp_path / "fixture-private" / "receiver"
    select_source("none", apple_receiver_token_file=target)
    created = RUNNER.invoke(cli.app, ["apple-token"])
    assert created.exit_code == 0
    first = target.read_text().strip()
    assert len(first) == 43 and first not in created.output and str(target) not in created.output
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    exists = RUNNER.invoke(cli.app, ["apple-token", "--file", str(target)])
    assert (
        exists.exit_code == 1 and first not in exists.output and target.read_text().strip() == first
    )
    rotated = RUNNER.invoke(cli.app, ["apple-token", "--rotate"])
    second = target.read_text().strip()
    assert rotated.exit_code == 0 and len(second) == 43 and first != second
    assert second not in rotated.output and stat.S_IMODE(target.stat().st_mode) == 0o600


def test_token_rotation_replaces_symlink_without_writing_its_target(select_source, tmp_path):
    select_source("none")
    assert RUNNER.invoke(cli.app, ["apple-token"]).exit_code == 2
    protected = tmp_path / "protected"
    protected.write_text("synthetic-existing-content")
    link = tmp_path / "link"
    link.symlink_to(protected)
    command = ["apple-token", "--file", str(link)]
    assert RUNNER.invoke(cli.app, command).exit_code == 1
    assert RUNNER.invoke(cli.app, [*command, "--rotate"]).exit_code == 0
    assert not link.is_symlink() and protected.read_text() == "synthetic-existing-content"


@pytest.mark.parametrize(
    "args",
    [
        ["apple-import", "synthetic-missing.xml"],
        ["apple-status"],
        ["apple-normalize"],
        ["apple-replay-pending"],
    ],
)
def test_disabled_commands_exit_before_accessing_file_or_database(select_source, monkeypatch, args):
    select_source("none")
    sessions = Mock(side_effect=AssertionError("database should not be opened"))
    monkeypatch.setattr(cli.context, "session_factory", sessions)
    result = RUNNER.invoke(cli.app, args)
    assert result.exit_code == 2
    assert result.stderr == "Apple Sağlık kaynağı bu kurulumda kapalı.\n"
    sessions.assert_not_called()


@pytest.mark.parametrize("archive", [False, True])
def test_import_reimport_status_and_replay(select_source, cli_database, tmp_path, archive):
    select_source()
    path = tmp_path / ("synthetic.zip" if archive else "synthetic.xml")
    path.write_bytes(zipped(xml(2)) if archive else xml(2))
    result = RUNNER.invoke(cli.app, ["apple-import", str(path)])
    assert result.exit_code == 0, result.output
    first = json.loads(result.stdout)
    assert (first["status"], first["origin"], first["filename"]) == ("done", "cli", path.name)
    assert first["summary"]["format"] == ("zip" if archive else "xml")
    assert first["records_new"] == first["rows_written"] == 2
    result = RUNNER.invoke(cli.app, ["apple-import", str(path)])
    assert result.exit_code == 0, result.output
    second = json.loads(result.stdout)
    assert second["records_new"] == second["rows_written"] == 0
    result = RUNNER.invoke(cli.app, ["apple-status"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "running": None,
        "imports": [second, first],
        "receiver": [],
        "pending_payloads": 0,
    }
    result = RUNNER.invoke(cli.app, ["apple-normalize", "--since", "2096-01-04"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["unchanged"] == 2


@pytest.mark.parametrize("malformed", [False, True])
def test_replay_pending_phone_body_once(
    select_source, cli_database, monkeypatch, tmp_path, malformed
):
    select_source()
    sessions = cli_database
    app, _ = build(monkeypatch, sessions, tmp_path)
    body = b'{"data":' if malformed else payload("Synthetic-Replay-Fixture")
    tables = (ApplePayload, AppleRawRecord, Steps, AppleImport)

    async def table_counts():
        return tuple([await count(sessions, table) for table in tables])

    async def deliver(headers):
        async with client(app) as phone:
            return await phone.post(APPLE_RECEIVER_PATH, headers=headers, content=body)

    async def leave_pending():
        async with apple_ownership(sessions) as owner:
            assert owner is not None
            busy = await deliver(AUTH | {"Automation-Aggregation": "hour"})
            assert busy.status_code == 503 and busy.headers["retry-after"] == "30"
        assert await table_counts() == (1, 0, 0, 0)

    async def status():
        async with client(app, "http://localhost") as local:
            response = await local.get(
                "/api/apple/status", headers={"Authorization": f"Bearer {UI_TOKEN}"}
            )
        assert response.status_code == 200
        return response.json()

    asyncio.run(leave_pending())
    pending = {"running": None, "imports": [], "receiver": [], "pending_payloads": 1}
    assert asyncio.run(status()) == pending
    assert json.loads(RUNNER.invoke(cli.app, ["apple-status"]).stdout) == pending

    result = RUNNER.invoke(cli.app, ["apple-replay-pending"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"processed": int(not malformed), "invalid": int(malformed)}
    expected = (1, 0, 0, 1) if malformed else (1, 1, 1, 1)
    assert asyncio.run(table_counts()) == expected
    completed = asyncio.run(status())
    assert completed["pending_payloads"] == 0
    [receipt] = completed["receiver"]
    assert (receipt["status"], receipt["error"]) == (
        ("failed", "format") if malformed else ("done", None)
    )

    again = RUNNER.invoke(cli.app, ["apple-replay-pending"])
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout) == {"processed": 0, "invalid": 0}
    duplicate = asyncio.run(deliver(AUTH | {"Automation-Aggregation": "day"}))
    assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}
    assert asyncio.run(table_counts()) == expected
    assert asyncio.run(status()) == completed

    async def check_archive():
        async with sessions() as session:
            (stored,) = await session.scalars(select(ApplePayload))
            (recorded,) = await session.scalars(select(AppleImport))
            assert stored.body == body and stored.headers["automation-aggregation"] == "hour"
            assert recorded.summary["payload_id"] == stored.id and recorded.bytes_read == len(body)
            if not malformed:
                (raw,) = await session.scalars(select(AppleRawRecord))
                assert raw.payload_id == stored.id and raw.body["aggregation"] == "hour"
                assert recorded.records_new == recorded.rows_written == 1

    asyncio.run(check_archive())


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("malformed", "dışa aktarması okunamadı"),
        ("missing-main", "dışa aktarması okunamadı"),
        ("upload", "yükleme boyutu"),
        ("decompressed", "Açılan dosya boyut"),
    ],
)
def test_cli_failure_exposes_no_input_paths_or_xml(
    select_source, cli_database, tmp_path, kind, expected
):
    select_source(apple_import_max_upload_bytes=2**20, apple_import_max_uncompressed=2**20)
    path = tmp_path / "synthetic.xml"
    large = HEAD + b" " * 2**20 + TAIL
    body = {
        "malformed": b"<HealthData><ConfidentialFixture></HealthData>",
        "missing-main": zipped(b"<gpx/>", PRIVATE_ROUTE),
        "upload": large,
        "decompressed": zipped(large),
    }[kind]
    path.write_bytes(body)
    result = RUNNER.invoke(cli.app, ["apple-import", str(path)])
    assert result.exit_code == 1
    assert expected in result.stderr
    assert "ConfidentialFixture" not in result.output and str(tmp_path) not in result.output
    assert (
        PRIVATE_ROUTE not in result.output and hashlib.sha256(body).hexdigest() not in result.output
    )
    result = RUNNER.invoke(cli.app, ["apple-status"])
    status = json.loads(result.stdout)
    assert status["running"] is None and status["imports"][0]["status"] == "failed"


def test_cli_prints_the_package(select_source, cli_database, tmp_path):
    select_source()
    path = tmp_path / "fixture-package.xml"
    body = xml(2)
    path.write_bytes(body)
    first_run = RUNNER.invoke(cli.app, ["apple-import", str(path)])
    assert first_run.exit_code == 0, first_run.output
    first = json.loads(first_run.stdout)
    assert first["package"]["sha256"] == hashlib.sha256(body).hexdigest()
    assert first["package"]["byte_size"] == len(body)
    assert first["package"]["previous"] is None
    repeat_run = RUNNER.invoke(cli.app, ["apple-import", str(path)])
    assert repeat_run.exit_code == 0, repeat_run.output
    repeat = json.loads(repeat_run.stdout)
    assert repeat["package"]["previous"] == {
        "import_id": first["id"],
        "started_at": first["started_at"],
        "count": 1,
    }


def test_verify_package_guard_error_omits_member_names_and_digest(
    select_source, cli_database, tmp_path
):
    select_source()
    path = tmp_path / "synthetic.zip"
    body = zipped(b"<gpx/>", PRIVATE_ROUTE)
    path.write_bytes(body)
    assert RUNNER.invoke(cli.app, ["apple-import", str(path)]).exit_code == 1
    guard = "apple_import_package_members_no_update"

    async def remove_guard():
        async with cli_database.begin() as session:
            await session.execute(text(f"DROP TRIGGER {guard}"))

    asyncio.run(remove_guard())
    result = RUNNER.invoke(cli.app, ["verify"])
    assert result.exit_code == 1
    assert f"protective trigger missing: apple_import_package_members.{guard}" in result.stderr
    assert PRIVATE_ROUTE not in result.output
    assert hashlib.sha256(body).hexdigest() not in result.output
