"""Exercise the worker smoke contract without invoking Docker or PostgreSQL."""

import hashlib
import http.client
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from app.cli.plugin_authoring import check_index
from app.services.operations.plugin_catalog import PluginCatalog
from app.services.operations.plugin_install import verified_archive
from scripts import compose_plugin_worker as smoke
from scripts import compose_plugin_worker_fixture as fixture
from scripts import compose_plugin_worker_probe as probe
from tests.test_plugin_catalog import MemoryCatalogStore

PRIVATE = "synthetic-private-value-never-log-this"
CAP = 768 * 1024**2
APP = {
    "pid": 2,
    "start": 110,
    "uids": [10001, 10001],
    "address_space": [-1, -1],
    "nice": 0,
    "oom": 0,
}
WORKER = {"pid": 16, "parent": 2, "start": 118}
CALLBACK = {
    "pid": 16,
    "parent": 2,
    "uid": 10001,
    "euid": 10001,
    "address_space": [CAP, CAP],
    "files": [64, 64],
    "core": [0, 0],
    "nice": 10,
    "oom": 800,
    "oom_diagnostic": None,
}
STOPPED = {"Status": "exited", "ExitCode": 0, "Pid": 0, "OOMKilled": False}


async def test_generated_overlay_and_catalog_use_the_regular_archive_verifier(
    tmp_path, monkeypatch
):
    override = fixture.prepare(tmp_path)
    paths = json.loads(override.read_text())["services"]
    mount = {
        "type": "bind",
        "source": str(tmp_path / "worker-registry"),
        "target": fixture.REGISTRY,
        "read_only": True,
    }
    assert paths == {name: {"volumes": [mount]} for name in ("app", "plugin-migrations")}
    root = Path(mount["source"])
    index = check_index(root / "index.json")
    (entry,) = index["plugins"]
    (release,) = entry["releases"]
    archived = root / "archives" / (release["sha256"] + ".tar.gz")
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == release["sha256"]
    assert archived.stat().st_mode & 0o777 == 0o644

    catalog = PluginCatalog(root, MemoryCatalogStore())
    async with verified_archive(catalog, release, fixture.OWNER, tmp_path / "staging") as artifact:
        entrypoint, _ = artifact.manifest["entrypoint"].split(":")
        backend = artifact.root / entrypoint / "__init__.py"
        assert backend.read_text() == fixture.BACKEND
        # This source is executable and its import witness fires before setup.
        witness = tmp_path / "worker-journal"
        scope = {}
        exec(
            compile(
                backend.read_text().replace(repr(fixture.JOURNAL), repr(str(witness))),
                "fixture.py",
                "exec",
            ),
            scope,
        )
        monkeypatch.setattr(probe, "JOURNAL", str(witness))
        assert probe.journal() == [["import", os.getpid(), os.getppid()]]
        await scope["Hooks"]().stop()
        assert probe.journal()[-1] == ["stop", os.getpid(), os.getppid()]


@pytest.mark.parametrize(
    "inherited,nice,oom,diagnostic",
    [
        ([-1, -1], 0, 800, None),
        ([512 * 1024**2, -1], 8, 900, None),
        ([CAP, CAP], 15, 0, "oom_adjustment_unavailable"),
        ([-1, -1], -5, None, "oom_adjustment_unavailable"),
    ],
)
def test_worker_limits_are_compared_to_the_actual_parent(inherited, nice, oom, diagnostic):
    cap = min([CAP, *(limit for limit in inherited if limit >= 0)])
    smoke.verify_limits(
        {**APP, "address_space": inherited, "nice": nice},
        {
            **CALLBACK,
            "address_space": [cap, cap],
            "nice": min(19, nice + 10),
            "oom": oom,
            "oom_diagnostic": diagnostic,
        },
    )


@pytest.mark.parametrize(
    "field,value,step",
    [
        ("address_space", [CAP, CAP + 1], "limits"),
        ("files", [64, 65], "limits"),
        ("core", [1, 1], "limits"),
        ("nice", 9, "limits"),
        ("oom", 799, "oom"),
        ("oom_diagnostic", PRIVATE, "oom"),
        ("oom_diagnostic", "unobserved", "oom"),
    ],
)
def test_worker_limit_mismatches_fail_without_echoing_values(field, value, step, capsys):
    with pytest.raises(RuntimeError, match=step + " failed"):
        smoke.verify_limits(APP, {**CALLBACK, field: value})
    assert PRIVATE not in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [{"pid": 2}, {"parent": 3}, {"uid": 10002}, {"euid": 10002}, {"pid": True}],
)
def test_identity_rejects_app_pid_wrong_parent_and_foreign_uid(change):
    process = smoke.Snapshot({"workers": [WORKER]}, APP)
    with pytest.raises(RuntimeError, match="identity failed"):
        smoke.verify_identity(process, {**CALLBACK, **change})


@pytest.mark.parametrize("workers", [None, [PRIVATE], [{"pid": 8}]])
def test_zero_workers_requires_a_real_empty_population(workers):
    process = smoke.Snapshot({"boot": 10, "workers": workers, "zombies": [], "journal": []}, APP)
    with pytest.raises(RuntimeError, match="population failed"):
        process.population(0)


@pytest.mark.parametrize(
    "change,elapsed",
    [
        ({"Status": PRIVATE}, 0.4),
        ({"Pid": 10}, 0.4),
        ({"ExitCode": 137}, 0.4),
        ({"OOMKilled": True}, 0.4),
        ({"OOMKilled": None}, 0.4),
        ({}, 20.001),
    ],
)
def test_shutdown_rejects_unclean_or_late_engine_state(change, elapsed, capsys):
    smoke.verify_stop(20, 0.4, STOPPED)
    with pytest.raises(RuntimeError, match="shutdown failed"):
        smoke.verify_stop(20, elapsed, {**STOPPED, **change})
    assert PRIVATE not in capsys.readouterr().out


def test_proc_stat_handles_parentheses_and_reads_worker_bootstrap(tmp_path):
    path = tmp_path / "17"
    path.mkdir()
    fields = ["S", "2", *["0"] * 14, "10", "0", "0", "123"]
    (path / "stat").write_text("17 (name ) with parentheses) " + " ".join(fields))
    (path / "cmdline").write_bytes(b"python\0-c\0" + probe.WORKER + b"\0")
    item = probe.process(path)
    assert {key: item[key] for key in ("pid", "parent", "nice", "start")} == {
        "pid": 17,
        "parent": 2,
        "nice": 10,
        "start": 123,
    }
    assert probe.is_worker(item)


@pytest.mark.parametrize("actual_start", [WORKER["start"], 999])
def test_sigkill_is_fenced_to_the_exact_pidfd_and_generation(monkeypatch, actual_start):
    calls = []
    monkeypatch.setattr(probe.os, "pidfd_open", lambda pid: pid + 30, raising=False)
    monkeypatch.setattr(probe.os, "close", lambda fd: calls.append(("close", fd)))
    monkeypatch.setattr(probe, "ids", lambda pid: [os.getuid(), os.geteuid()])
    monkeypatch.setattr(
        probe,
        "process",
        lambda path: {
            **WORKER,
            "start": actual_start,
            "cmd": [probe.WORKER],
        },
    )
    monkeypatch.setattr(
        probe.signal,
        "pidfd_send_signal",
        lambda fd, sig: calls.append(("kill", fd, sig)),
        raising=False,
    )
    if actual_start == WORKER["start"]:
        probe.kill_worker(WORKER["pid"], WORKER["start"])
        assert calls == [("kill", 46, signal.SIGKILL), ("close", 46)]
    else:
        with pytest.raises(RuntimeError, match="worker_identity_changed"):
            probe.kill_worker(WORKER["pid"], WORKER["start"])
        assert calls == [("close", 46)]


def test_command_does_not_echo_output_arguments_or_environment(capsys):
    env = {"APP_PORT": "23000", "APP_UI_TOKEN": PRIVATE}

    def refused(*args, **kwargs):
        assert kwargs == {"env": env, "check": False, "capture": True}
        return subprocess.CompletedProcess(args, 27, PRIVATE, PRIVATE)

    drill = smoke.Drill(env, refused, refused)
    with pytest.raises(RuntimeError, match="sigkill failed") as error:
        drill.command("sigkill", refused, PRIVATE)
    logged = capsys.readouterr().out
    assert "exit=27" in logged
    assert PRIVATE not in logged + str(error.value)


def test_browser_uses_cookie_and_same_origin_without_printing_secrets(monkeypatch, capsys):
    session = "s" * 43
    calls = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 23000, 5)

        def request(self, method, path, body, headers):
            calls.append((method, path, body, headers))

        def getresponse(self):
            response = type("Response", (), {})()
            response.status = 303 if len(calls) == 1 else 400
            response.read = lambda limit: json.dumps({"detail": PRIVATE}).encode()
            response.getheader = lambda name, default: f"{smoke.COOKIE}={session}; HttpOnly"
            return response

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    browser = smoke.Browser("23000")
    browser.login(PRIVATE)
    status, payload = browser.post(smoke.OWNER + "/preflight", {"version": fixture.VERSION})
    first, second = calls
    assert first[:3] == ("POST", "/login", f"token={PRIVATE}")
    assert "Cookie" not in first[3] and second[3]["Cookie"] == f"{smoke.COOKIE}={session}"
    assert first[3]["Origin"] == second[3]["Origin"] == "http://healthos.localhost:23000"
    assert first[3]["Host"] == second[3]["Host"] == "healthos.localhost:23000"
    assert second[3]["X-HealthOS-Request"] == "1"
    assert status == 400 and smoke.code(payload["detail"]) == "unknown"
    assert PRIVATE not in capsys.readouterr().out and session not in capsys.readouterr().out


class Stack:
    """The observed Docker and HTTP replies in the mandatory acceptance sequence."""

    CID = "b" * 64
    OLD_OPERATION = "00000000-0000-4000-8000-000000000002"

    def __init__(self, defect):
        self.defect = defect
        self.commands = []
        self.calls = []
        self.boot = 10
        self.state = None
        self.error = None
        self.journal = []
        self.safe = False
        self.marked = False
        self.port = "23000"

    def login(self, token):
        assert token == PRIVATE

    def compose(self, *args, env, capture, check):
        assert capture and not check
        assert env["HEALTHOS_PLUGIN_REGISTRY"] == fixture.REGISTRY
        assert env["COMPOSE_FILE"].split(os.pathsep)[0] == "docker-compose.yml"
        assert PRIVATE not in " ".join(args)
        self.commands.append(args)
        output = ""
        if args[: len(smoke.PROBE)] == smoke.PROBE:
            probe_args = args[len(smoke.PROBE) :]
            if probe_args[0] == "snapshot":
                output = json.dumps(self.snapshot(probe_args[1:]))
            elif probe_args == ("kill", "16", "118"):
                self.state, self.error = "failed", "worker_crashed"
            else:
                pytest.fail(f"Unexpected probe command {probe_args!r}")
        elif args == ("ps", "--quiet", "app"):
            output = self.CID
        elif args == ("exec", "-T", "app", "healthos", "plugin", "safe-mode"):
            assert self.state == "active"
            self.marked = True
        elif args == ("stop", "app"):
            assert self.marked and self.state == "active"
            if self.defect != "stop-hook":
                self.journal.append(["stop", 16, 2])
        elif args == ("start", "app"):
            self.boot += 10
            self.safe = self.defect != "unsafe-boot"
        else:
            assert args == (
                "up",
                "--detach",
                "--no-deps",
                "--no-build",
                "plugin-migrations",
                "app",
            )
        return subprocess.CompletedProcess(args, 0, output, PRIVATE)

    def snapshot(self, previous):
        if previous:
            assert previous == ("16", "118")
        worker = self.state == "active" and not self.safe
        return {
            "supervised": True,
            "boot": self.boot,
            "age_ms": 10000,
            "apps": [APP],
            "workers": [WORKER] if worker else [],
            "zombies": [16] if previous and self.defect == "zombie" else [],
            "previous_present": bool(previous and self.defect == "old-pid"),
            "journal": self.journal,
        }

    def docker(self, *args, env, capture, check):
        assert capture and not check and args[-1] == self.CID
        self.commands.append(args)
        output = {
            ("inspect", "--format", "{{json .Config.StopTimeout}}"): 20,
            ("inspect", "--format", "{{json .State}}"): STOPPED,
        }[args[:-1]]
        return subprocess.CompletedProcess(args, 0, json.dumps(output), PRIVATE)

    def post(self, path, payload, *, timeout=5):
        self.calls.append((path, payload))
        # Work done inside the request waits as long as the UI does, not the 5 s probe limit.
        slow = path.endswith(("/preflight", "/install", "/enable"))
        assert timeout == (smoke.UI_REQUEST_SECONDS if slow else 5)
        if path == smoke.OWNER + "/preflight":
            assert payload == {"version": fixture.VERSION}
            return 200, {"ready": True, "handle": "h" * 43}
        if path == smoke.OWNER + "/exceed-address-space":
            assert payload == {} and self.state == "active"
            self.state, self.error = "failed", "worker_limit"
            return 503, {"detail": "extension_unavailable"}
        assert payload["handle"] == "h" * 43
        assert path == smoke.OWNER + ("/install" if self.state is None else "/enable")
        self.state = "pending_restart"
        return 200, {"status": "running", "stage": self.state, "id": self.OLD_OPERATION}

    def request(self, path):
        self.calls.append((path, None))
        if path == "/health/live":
            return 200, {}
        if path == "/api/dashboard":
            return 200, {"days": [{}] * 7}
        if path == f"{smoke.API}/operations/{self.OLD_OPERATION}":
            assert self.state == "pending_restart"
            self.state, self.error = "active", None
            self.boot += 10
            self.journal.append(["import", 16, 2])
            if self.defect == "parent-import":
                self.journal.append(["import", 2, 1])
            return 200, {"status": "succeeded", "stage": "succeeded"}
        if path == smoke.API:
            record = {
                "id": fixture.OWNER,
                "state": self.state,
                "error_code": self.error,
                "enabled": self.state == "active",
                "current_version": fixture.VERSION,
            }
            return 200, {"safe_mode": self.safe, "plugins": [record] if self.state else []}
        assert path == smoke.OWNER + "/probe"
        return (200, CALLBACK) if self.state == "active" and not self.safe else (404, {})


@pytest.mark.parametrize(
    "defect,step",
    [
        (None, None),
        ("parent-import", "import"),
        ("zombie", "population"),
        ("old-pid", "reap"),
        ("unsafe-boot", "population"),
        ("stop-hook", "shutdown-hook"),
    ],
)
def test_required_drill_runs_all_actions_and_fails_on_missing_evidence(
    tmp_path,
    monkeypatch,
    capsys,
    defect,
    step,
):
    stack = Stack(defect)
    monkeypatch.setattr(smoke, "Browser", lambda port: stack)
    monkeypatch.setattr(smoke.time, "sleep", lambda duration: None)
    env = {"APP_PORT": stack.port, "APP_UI_TOKEN": PRIVATE, "COMPOSE_FILE": "docker-compose.yml"}

    def run():
        smoke.verify(env, tmp_path, compose=stack.compose, docker=stack.docker)

    if step is not None:
        with pytest.raises(RuntimeError, match=step + " failed"):
            run()
    else:
        run()
        writes = [(path, payload) for path, payload in stack.calls if payload is not None]
        assert [path.removeprefix(smoke.OWNER) for path, _ in writes] == [
            "/preflight",
            "/install",
            "/preflight",
            "/enable",
            "/exceed-address-space",
            "/preflight",
            "/enable",
        ]
        assert (
            len(
                {
                    payload["idempotency_key"]
                    for _, payload in writes
                    if "idempotency_key" in payload
                }
            )
            == 3
        )
        assert stack.commands[-2:] == (
            [
                ("start", "app"),
                (*smoke.PROBE, "snapshot"),
            ]
        )
    logged = capsys.readouterr().out
    assert PRIVATE not in logged and Stack.CID not in logged and "h" * 43 not in logged
    if step in (None, "stop-hook"):
        assert "worker_crashed-core:" in logged and "worker_limit-core:" in logged
        assert "safe-mode-core:" in logged and "expected elapsed<=20s exited pid=0 exit=0" in logged
