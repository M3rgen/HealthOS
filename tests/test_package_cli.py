"""Exercise the public Typer commands with a synthetic snapshot and binary stdout."""

import asyncio
import gzip
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
import pytest_asyncio
from cli_records import cli_database as cli_database
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support.pg_backend import SESSION_TIME_ZONE
from test_package_export import CONFIGURED_DB, set_export_bind_password
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_verify_export import copied_cli as copied_cli
from typer.testing import CliRunner

from app.cli import main, package_commands
from app.services.archive.package.export import ExportPlan

RUNNER = CliRunner()
WARNING = (
    "This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir."
)


@pytest_asyncio.fixture
async def cli_sessions(package_sessions, monkeypatch):
    bound = package_sessions.kw["bind"]
    if bound.dialect.name != "postgresql":
        yield package_sessions
        return
    # Each CLI invocation has its own event loop. Asyncpg connections must stay on that loop.
    # The bind URL shows the scanner a configured password; connect with the server's own.
    url = bound.url.set(password=make_url(os.environ["DATABASE_URL"]).password)
    engine = create_async_engine(
        url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"server_settings": {"TimeZone": SESSION_TIME_ZONE}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    set_export_bind_password(sessions, monkeypatch, CONFIGURED_DB)
    try:
        yield sessions
    finally:
        await engine.dispose()


async def test_tty_binary_pipe_and_bilingual_stderr(
    cli_sessions, export_settings, copied_cli, monkeypatch, tmp_path
):
    class Terminal(io.BytesIO):
        def isatty(self):
            return True

    with monkeypatch.context() as terminal:
        terminal.setattr(package_commands.typer, "get_binary_stream", lambda _: Terminal())
        terminal.setattr(main, "SessionLocal", None)
        refused = RUNNER.invoke(main.app, ["export-package"])
    assert refused.exit_code == 2 and not refused.stdout_bytes
    assert refused.stderr.startswith(WARNING)
    assert "ZIP çıktısını" in refused.stderr

    monkeypatch.setattr(main, "SessionLocal", cli_sessions)
    monkeypatch.setattr(main, "get_settings", lambda: export_settings)
    flags = ["--no-derived", "--no-location"]
    plan = await asyncio.to_thread(RUNNER.invoke, main.app, ["export-package", "--plan", *flags])
    assert plan.exit_code == 0, plan.stderr
    estimate = json.loads(plan.stdout_bytes)
    result = await asyncio.to_thread(RUNNER.invoke, main.app, ["export-package", *flags])
    assert result.exit_code == 0, result.stderr
    with ZipFile(io.BytesIO(result.stdout_bytes)) as archive:
        manifest_bytes = archive.read("MANIFEST.json")
        manifest = json.loads(manifest_bytes)
        assert manifest["options"] == {"derived": False, "omit_gps_files_and_tracks": True}
        assert WARNING in archive.read("README.txt").decode()
    assert estimate["options"] == manifest["options"]
    assert estimate["upper_disk_bytes"] >= len(result.stdout_bytes)
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    assert result.stderr.startswith(WARNING)
    assert "--no-derived=1 --no-location=1" in result.stderr
    assert f"MANIFEST.json SHA-256 {digest}" in result.stderr
    assert WARNING.encode() not in result.stdout_bytes[:64]

    path = tmp_path / "package.zip"
    path.write_bytes(result.stdout_bytes)
    monkeypatch.setattr(main, "get_settings", lambda: None)
    for argument, status, message in (
        ([], 0, "Self-consistent"),
        (["--manifest-sha256", digest], 0, "Verified against the supplied manifest digest"),
        (["--manifest-sha256", "0" * 64], 1, "manifest_digest"),
        (["--manifest-sha256", "bad"], 2, "Invalid manifest SHA-256"),
    ):
        verified = RUNNER.invoke(main.app, ["verify-package", str(path), *argument])
        assert verified.exit_code == status, verified.output
        assert verified.stderr.startswith(WARNING)
        if status == 0:
            assert (
                message in verified.stdout
                and "GPS dosyaları ve rotalar çıkarıldı 1" in verified.stdout
            )
        else:
            assert message in verified.stderr and not verified.stdout


def test_plan_flags_and_exit_codes(monkeypatch, cli_database, export_settings):
    monkeypatch.setattr(main, "get_settings", lambda: export_settings)
    plan = AsyncMock(return_value=ExportPlan((), 0, None, ()))
    monkeypatch.setattr(package_commands, "plan_export", plan)
    args = ["export-package", "--plan", "--no-location", "--no-derived"]
    result = RUNNER.invoke(main.app, args)
    assert result.exit_code == 0, result.stderr
    options = plan.await_args.args[1]
    assert not options.derived and options.omit_gps_files_and_tracks
    document = json.loads(result.stdout_bytes)
    assert document["options"] == {"derived": False, "omit_gps_files_and_tracks": True}
    assert document["encrypted"] is False and document["upper_disk_bytes"] is None
    assert result.stderr.startswith(WARNING)
    invalid = RUNNER.invoke(main.app, [*args, "--unknown"])
    assert invalid.exit_code == 2 and not invalid.stdout
    assert plan.await_count == 1
    plan.side_effect = OSError("private fixture detail")
    failed = RUNNER.invoke(main.app, args)
    assert failed.exit_code == 1 and not failed.stdout
    assert failed.stderr.startswith(WARNING)
    assert "private fixture detail" not in failed.stderr


def test_broken_stdout_pipe_exits_one():
    program = """
from app.cli import main, package_commands
async def broken_pipe(sink, options, *, plan):
    sink.write(b"x" * 65536)
package_commands._export = broken_pipe
main.app(["export-package"])
"""
    with subprocess.Popen(
        [sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        process.stdout.close()
        stderr = process.stderr.read()
        assert process.wait(timeout=10) == 1
    assert stderr.decode().startswith(WARNING)
    assert b"Traceback" not in stderr and b"BrokenPipeError" not in stderr


@pytest.mark.parametrize("mode", ["gzip", "file", "process"])
def test_export_preserves_stdout_stream(tmp_path, mode):
    with io.BytesIO() as buffer:
        with ZipFile(buffer, "w") as archive:
            archive.writestr("fixture", b"synthetic archive member")
        payload = buffer.getvalue()
    path = tmp_path / "output"
    program = """
import gzip
import sys
from contextlib import nullcontext, redirect_stdout

from app.cli import main, package_commands

async def snapshot(sink, options, *, plan):
    sink.write(sys.stdin.buffer.read())
    sink.flush()

package_commands._export = snapshot
mode, path = sys.argv[1:]
if mode == "process":
    output = nullcontext(sys.stdout)
else:
    opener = gzip.open if mode == "gzip" else open
    output = opener(path, "wt", encoding="utf-8")
with output as stream, redirect_stdout(stream):
    if mode != "gzip":
        stream.buffer.write(b"envelope\\n")
    main.app(["export-package"])
"""
    result = subprocess.run(
        [sys.executable, "-c", program, mode, str(path)],
        input=payload,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    if mode == "process":
        assert result.stdout == b"envelope\n" + payload
    else:
        assert not result.stdout
        if mode == "gzip":
            assert gzip.decompress(path.read_bytes()) == payload
        else:
            assert path.read_bytes() == b"envelope\n" + payload


@pytest.mark.parametrize(
    "token,status",
    [("Abcdef-012345678", 0), ("A" * 64, 0), ("a" * 15, 2), ("a" * 65, 2), ("a" * 15 + "_", 2)],
)
def test_export_run_token_is_validated_without_changing_the_plan(
    monkeypatch, cli_database, export_settings, token, status
):
    monkeypatch.setattr(main, "get_settings", lambda: export_settings)
    plan = AsyncMock(return_value=ExportPlan((), 0, None, ()))
    monkeypatch.setattr(package_commands, "plan_export", plan)
    baseline = RUNNER.invoke(main.app, ["export-package", "--plan"])
    result = RUNNER.invoke(main.app, ["export-package", "--plan", "--run-token", token])
    assert result.exit_code == status, result.stderr
    if status == 0:
        assert result.stdout_bytes == baseline.stdout_bytes
    else:
        assert not result.stdout_bytes and "geçersiz" in result.stderr
    assert plan.await_count == 1 + (status == 0)


@pytest.mark.parametrize(
    "blocked_output,repeat_term", [(False, False), (True, False), (False, True)]
)
def test_sigterm_stops_output_and_rolls_back_export(blocked_output, repeat_term):
    program = """
import asyncio
import sys
from types import SimpleNamespace

from aiosqlite import Connection
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cli import main, package_commands

engine = create_async_engine("sqlite+aiosqlite://")
sessions = async_sessionmaker(engine)
package_commands.context = SimpleNamespace(
    sessions=sessions, settings=lambda: None, run=asyncio.run
)
package_commands.daily_checks = lambda _: None

original_rollback = Connection.rollback

async def wait_for_second_term(connection):
    Connection.rollback = original_rollback
    print("rollback-started", file=sys.stderr, flush=True)
    await asyncio.to_thread(sys.stdin.buffer.read)
    await original_rollback(connection)

async def snapshot(session, sink, options, checks):
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE fixture (id integer)"))
    try:
        async with session.begin():
            await session.execute(text("INSERT INTO fixture VALUES (1)"))
            if sys.argv[2] == "True":
                Connection.rollback = wait_for_second_term
            sink.write(b"start")
            print("stream-ready", file=sys.stderr, flush=True)
            if sys.argv[1] == "True":
                sink.write(b"x" * (16 * 1024**2))
            await asyncio.sleep(30)
    finally:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM fixture")) == 0
        await engine.dispose()
        print("rollback", file=sys.stderr, flush=True)
        sink.write(b"cleanup")

package_commands.export_snapshot = snapshot
main.app(["export-package"])
"""
    with subprocess.Popen(
        [sys.executable, "-c", program, str(blocked_output), str(repeat_term)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            for line in process.stderr:
                if line == b"stream-ready\n":
                    break
            else:
                pytest.fail("The exporter exited before the transaction started")
            process.send_signal(signal.SIGTERM)
            if repeat_term:
                assert process.stderr.readline() == b"rollback-started\n"
                process.send_signal(signal.SIGTERM)
            process.stdin.close()
            assert process.wait(timeout=5) == 128 + signal.SIGTERM
            stdout, stderr = process.stdout.read(), process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()
    assert stdout.startswith(b"start") and b"cleanup" not in stdout
    assert b"rollback\n" in stderr and b"Traceback" not in stderr
    assert b"Export interrupted." in stderr


def test_sigterm_deadline_survives_a_stalled_export_teardown():
    program = """
import asyncio
import sys

from app.cli import main, package_commands

async def stalled_snapshot(sink, options, *, plan):
    try:
        print("stream-ready", file=sys.stderr, flush=True)
        await asyncio.Event().wait()
    finally:
        await asyncio.Event().wait()

package_commands._export = stalled_snapshot
main.app(["export-package"])
"""
    with subprocess.Popen(
        [sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            for line in process.stderr:
                if line == b"stream-ready\n":
                    break
            else:
                pytest.fail("The exporter exited before the transaction started")
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=4)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == -signal.SIGKILL
    assert not stdout and b"Traceback" not in stderr


def test_export_names_a_reserved_extra_type_instead_of_failing_generically(monkeypatch):
    """An installation configured with an extra type the FIT path reserves stops with the
    configuration's own fixed message (the same as at start-up), not "Archive export failed"."""
    from app.core.config import Settings

    def configured():
        return Settings(_env_file=None, extra_data_types=["garmin-fit-custom"])

    monkeypatch.setattr(main, "get_settings", configured)
    result = RUNNER.invoke(main.app, ["export-package", "--plan"])
    assert result.exit_code == 1 and not result.stdout
    assert "EXTRA_DATA_TYPES: garmin-fit-custom is reserved for FIT file imports" in result.stderr
    assert "Archive export failed" not in result.stderr
