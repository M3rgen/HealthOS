"""PostgreSQL client selection for integration tests."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

DOCKER = shutil.which("docker") or "docker"


def _skip_or_fail(message: str) -> None:
    if os.environ.get("HEALTHOS_REQUIRE_PG_CLIENT") == "1":
        pytest.fail(message)
    pytest.skip(message)


def _major(version: str) -> int:
    match = re.search(r"(\d+)(?:\.\d+)?", version)
    assert match, f"unparsable version: {version!r}"
    return int(match.group(1))


class _Client:
    """PostgreSQL client tools reaching the test server, as binaries or inside a container."""

    def __init__(self, url, container: str, bin_dir: str) -> None:
        self.container = container
        self.bin_dir = bin_dir
        self.user = url.username or "postgres"
        self.database = url.database or ""
        # A container's tools use its local socket; host binaries use the server's TCP port.
        self.address = [] if container else ["-h", url.host or "", "-p", str(url.port or 5432)]
        self.env = {**os.environ, "PGUSER": self.user, "PGPASSWORD": url.password or ""}

    def run(
        self, tool: str, *args: str, check: bool = True, timeout: float | None = None
    ) -> subprocess.CompletedProcess:
        if self.container:
            argv = [DOCKER, "exec", "-e", "PGUSER", "-e", "PGPASSWORD", self.container, tool]
        else:
            argv = [str(Path(self.bin_dir) / tool)]
        return subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            check=check,
            env=self.env,
            timeout=timeout,
        )

    def psql(self, sql: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.run("psql", *self.address, "-d", self.database, "-XAtc", sql, check=check)


@pytest.fixture
def client_tools(database_url) -> _Client:
    container = os.environ.get("HEALTHOS_PG_DOCKER", "")
    bin_dir = os.environ.get("HEALTHOS_PG_BIN", "")
    if not container and not bin_dir:
        found = shutil.which("pg_dump")
        bin_dir = str(Path(found).parent) if found else ""
    if not container and not (bin_dir and (Path(bin_dir) / "pg_dump").exists()):
        _skip_or_fail("set HEALTHOS_PG_DOCKER or HEALTHOS_PG_BIN to PostgreSQL client tools")
    client = _Client(make_url(database_url), container, bin_dir)
    server = client.psql("SHOW server_version").stdout
    dump = client.run("pg_dump", "--version").stdout.split()[-1]
    if _major(dump) < _major(server):
        _skip_or_fail(f"pg_dump {dump} cannot dump a server of version {server.strip()}")
    return client
