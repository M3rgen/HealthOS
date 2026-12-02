"""Mandatory plugin-worker acceptance using the smoke stack's production services."""

from __future__ import annotations

import http.client
import json
import os
import re
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlencode

if __package__:
    from . import compose_plugin_worker_fixture as fixture
else:
    import compose_plugin_worker_fixture as fixture

PREFIX = "Compose plugin worker"
PROBE = ("exec", "-T", "app", "python", "-m", "scripts.compose_plugin_worker_probe")
API = "/api/plugins"
# Preflight and activation do their work inside the request: about 3 s on an Apple M-series
# Colima VM (admission 1.2 s, staging 1.9 s), more than 5 s on a hosted x86 runner. Wait as long
# as the UI does (REQUEST_TIMEOUT_MS in frontend/src/api.js).
UI_REQUEST_SECONDS = 20
OWNER = f"{API}/{fixture.OWNER}"
MAX_AS = 768 * 1024**2
COOKIE = "healthos_ui"
BOOT_ENV = {
    "APP_PUBLIC_URL": "",
    "HEALTHOS_PLUGINS_ENABLED": "true",
    "HEALTHOS_PLUGINS_SAFE_MODE": "false",
    "HEALTHOS_PLUGIN_MANAGED_RESTART": "auto",
}
DIAGNOSTICS = {
    "archive_unavailable",
    "auth_required",
    "browser_session_required",
    "extension_unavailable",
    "invalid_activation_state",
    "invalid_management_request",
    "invalid_route_result",
    "management_unavailable",
    "migration_failed",
    "migration_refused",
    "operation_not_found",
    "restart_unavailable",
    "route_failed",
    "route_unavailable",
    "safe_mode",
    "stale_catalog",
    "unsupported_runtime",
    "worker_crashed",
    "worker_limit",
    "worker_timeout",
    "worker_start_failed",
    "worker_unavailable",
}
STATES = {
    "active",
    "disabled",
    "failed",
    "removed",
    "staged",
    "migrating",
    "starting",
    "pending_restart",
    "pending",
    "running",
    "succeeded",
    "cancelled",
    "incomplete",
}


def evidence(step, expected, seen, *, ok):
    print(f"{PREFIX} {step}: expected {expected}; observed {seen}", flush=True)
    if not ok:
        raise RuntimeError(f"{PREFIX} {step} failed")


def code(value, allowed=DIAGNOSTICS):
    return value if isinstance(value, str) and value in allowed else "unknown"


def number(value, low=0, high=2**63 - 1):
    return value if type(value) is int and low <= value <= high else None


def pair(value, low=0):
    if type(value) is list and len(value) == 2:
        return tuple(number(item, low) for item in value)
    return (None, None)


def objects(value):
    if type(value) is list and all(type(item) is dict for item in value):
        return value
    return []


def json_value(raw):
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        return None


def as_object(value):
    return value if type(value) is dict else {}


def wait_until(observe, ready, *, seconds, interval=0.25):
    deadline = time.monotonic() + seconds
    while True:
        value = observe()
        remaining = deadline - time.monotonic()
        if ready(value) or remaining <= 0:
            return value
        time.sleep(min(interval, remaining))


class Browser:
    def __init__(self, port):
        self.port = int(port)
        # The app serves sessions only on its canonical loopback name; the published port is
        # reached on 127.0.0.1 so the check does not depend on the host resolver.
        self.authority = f"healthos.localhost:{self.port}"
        self.origin = f"http://{self.authority}"
        self.cookie = ""

    def request(self, path, *, method="GET", body=None, login=False, timeout=5):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Host": self.authority}
        if self.cookie:
            headers["Cookie"] = f"{COOKIE}={self.cookie}"
        if method == "POST":
            headers.update({"Origin": self.origin, "X-HealthOS-Request": "1"})
            headers["Content-Type"] = (
                "application/x-www-form-urlencoded" if login else "application/json"
            )
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            raw = response.read(1024 * 1024)
            if login and response.status == 303:
                self.set_cookie(response.getheader("Set-Cookie", ""))
            return response.status, as_object(json_value(raw))
        except (OSError, http.client.HTTPException):
            return 0, {}
        finally:
            connection.close()

    def set_cookie(self, header):
        cookies = SimpleCookie()
        try:
            cookies.load(header)
        except CookieError:
            return
        morsel = cookies.get(COOKIE)
        if morsel and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", morsel.value):
            self.cookie = morsel.value

    def login(self, token):
        self.cookie = ""
        status, _ = self.request(
            "/login",
            method="POST",
            body=urlencode({"token": token}),
            login=True,
        )
        evidence(
            "login",
            "HTTP 303 cookie=true",
            f"HTTP {status} cookie={bool(self.cookie)}",
            ok=status == 303 and bool(self.cookie),
        )

    def post(self, path, payload, *, timeout=5):
        return self.request(path, method="POST", body=json.dumps(payload), timeout=timeout)


class Drill:
    def __init__(self, env, compose, docker):
        self.env, self.compose, self.docker = env, compose, docker
        self.browser = Browser(env["APP_PORT"])

    def command(self, step, command, *args):
        result = command(*args, env=self.env, capture=True, check=False)
        evidence(
            step,
            "exit=0",
            f"exit={number(result.returncode, -255, 255)}",
            ok=result.returncode == 0,
        )
        return result.stdout

    def snapshot(self, *, previous=None):
        suffix = (
            ("snapshot",)
            if previous is None
            else (
                "snapshot",
                str(previous["pid"]),
                str(previous["start"]),
            )
        )
        value = as_object(json_value(self.command("proc", self.compose, *PROBE, *suffix)))
        apps = objects(value.get("apps"))
        evidence(
            "supervisor",
            "pid1=compose uvicorn=1 json=true",
            f"pid1={value.get('supervised') is True} uvicorn={len(apps)} json={bool(value)}",
            ok=value.get("supervised") is True and len(apps) == 1,
        )
        return Snapshot(value, apps[0])

    def live(self):
        result = wait_until(
            lambda: self.browser.request("/health/live")[0],
            lambda status: status == 200,
            seconds=20,
        )
        evidence("boot-live", "HTTP 200", f"HTTP {result}", ok=result == 200)

    def core(self, step):
        live, _ = self.browser.request("/health/live")
        dashboard, body = self.browser.request("/api/dashboard")
        days = body.get("days")
        is_dashboard = type(days) is list and len(days) == 7
        evidence(
            step,
            "live=200 dashboard=200 dashboard_days=7",
            f"live={live} dashboard={dashboard} days={len(days) if is_dashboard else 'invalid'}",
            ok=(live, dashboard) == (200, 200) and is_dashboard,
        )

    def inventory(self):
        status, body = self.browser.request(API)
        evidence(
            "inventory",
            "HTTP 200 plugins=array",
            f"HTTP {status}",
            ok=status == 200 and type(body.get("plugins")) is list,
        )
        return body

    def activate(self, action, key, process):
        age = process.age_ms
        evidence(
            "restart-policy", "supervisor_age_ms>=0", f"supervisor_age_ms={age}", ok=age is not None
        )
        # The real Compose supervisor refuses a restart until it has been up for ten seconds.
        time.sleep(max(0, 10.1 - age / 1000))
        status, candidate = self.browser.post(
            OWNER + "/preflight", {"version": fixture.VERSION}, timeout=UI_REQUEST_SECONDS
        )
        handle = candidate.get("handle")
        ready = (
            candidate.get("ready") is True
            and isinstance(handle, str)
            and bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", handle))
        )
        evidence(
            "preflight",
            "HTTP 200 ready=true",
            f"HTTP {status} ready={ready} detail={code(candidate.get('detail'))}",
            ok=status == 200 and ready,
        )
        print(f"{PREFIX} {action}: waiting for preflight-backed managed restart", flush=True)
        status, operation = self.browser.post(
            OWNER + "/" + action,
            {
                "handle": handle,
                "idempotency_key": key,
            },
            timeout=UI_REQUEST_SECONDS,
        )
        stage, state = code(operation.get("stage"), STATES), code(operation.get("status"), STATES)
        evidence(
            action,
            "HTTP 200 pending_restart/running",
            f"HTTP {status} {stage}/{state} detail={code(operation.get('detail'))}",
            ok=(status, stage, state) == (200, "pending_restart", "running"),
        )
        self.wait_for_operation(operation.get("id"))

    def wait_for_operation(self, operation_id):
        valid = isinstance(operation_id, str) and bool(
            re.fullmatch(
                r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}",
                operation_id,
            )
        )
        evidence("operation-id", "uuid=true", f"uuid={valid}", ok=valid)
        status, result = wait_until(
            lambda: self.browser.request(f"{API}/operations/{operation_id}"),
            lambda item: (
                item[1].get("status") in ("succeeded", "failed", "cancelled", "incomplete")
            ),
            seconds=20,
        )
        state, stage = code(result.get("status"), STATES), code(result.get("stage"), STATES)
        error = code(result.get("error_code"))
        evidence(
            "restart",
            "HTTP 200 succeeded/succeeded",
            f"HTTP {status} {state}/{stage} error={error}",
            ok=(status, state, stage) == (200, "succeeded", "succeeded"),
        )

    def active(self, prior):
        inventory = self.inventory()
        plugin = find_plugin(inventory)
        state = code(plugin.get("state"), STATES)
        enabled = plugin.get("enabled") is True and plugin.get("current_version") == fixture.VERSION
        evidence(
            "active",
            "active enabled=true",
            f"{state} enabled={enabled}",
            ok=state == "active" and enabled,
        )
        process = self.snapshot()
        process.population(1)
        evidence(
            "managed-restart",
            "new_pid_namespace=true",
            f"new_pid_namespace={process.boot != prior.boot}",
            ok=process.boot is not None and process.boot != prior.boot,
        )
        status, callback = self.browser.request(OWNER + "/probe")
        detail = "none" if status == 200 else code(callback.get("detail"))
        evidence("route", "HTTP 200", f"HTTP {status} detail={detail}", ok=status == 200)
        worker = process.workers[0]
        verify_identity(process, callback)
        verify_limits(process.app, callback)
        new_import = ["import", worker["pid"], process.app["pid"]]
        observed = process.journal == [*prior.journal, new_import]
        evidence(
            "import",
            "only callback worker imported=true",
            f"only_callback_worker_imported={observed}",
            ok=observed,
        )
        return process

    def failure(self, expected, before):
        def state():
            status, body = self.browser.request(API)
            return status, find_plugin(body)

        status, plugin = wait_until(
            state,
            lambda item: item[1].get("state") == "failed",
            seconds=7,
        )
        failed = code(plugin.get("state"), STATES)
        error = code(plugin.get("error_code"))
        disabled = plugin.get("enabled") is False
        evidence(
            "worker-failure",
            f"HTTP 200 failed/{expected} enabled=false",
            f"HTTP {status} {failed}/{error} disabled={disabled}",
            ok=(status, failed, error, disabled) == (200, "failed", expected, True),
        )
        route, _ = self.browser.request(OWNER + "/probe")
        evidence("withdrawal", "HTTP 404", f"HTTP {route}", ok=route == 404)
        self.core(expected + "-core")
        # Observe after withdrawal, as well as checking the persisted disabled state.
        time.sleep(1)
        after = self.snapshot(previous=before.workers[0])
        after.population(0)
        same_app = before.boot == after.boot and before.app_identity == after.app_identity
        unchanged = after.journal == before.journal
        evidence(
            "reap",
            "same_app=true original_absent=true new_imports=false",
            f"same_app={same_app} original_absent={after.previous_absent} "
            f"new_imports={not unchanged}",
            ok=same_app and after.previous_absent and unchanged,
        )
        return after

    def stop(self):
        target = self.command("container-id", self.compose, "ps", "--quiet", "app").strip()
        valid = bool(re.fullmatch(r"[0-9a-f]{64}", target))
        evidence("container-id-shape", "container=true", f"container={valid}", ok=valid)
        grace = self.inspect(target, "{{json .Config.StopTimeout}}")
        evidence(
            "stop-budget",
            "positive inspect stop_grace_seconds",
            f"stop_grace_seconds={number(grace)}",
            ok=number(grace, 1) is not None,
        )
        print(f"{PREFIX} stop: waiting for ordinary Compose stop", flush=True)
        started = time.monotonic()
        self.command("stop", self.compose, "stop", "app")
        elapsed = time.monotonic() - started
        result = self.inspect(target, "{{json .State}}")
        verify_stop(grace, elapsed, as_object(result))

    def inspect(self, target, template):
        return json_value(
            self.command(
                "inspect",
                self.docker,
                "inspect",
                "--format",
                template,
                target,
            )
        )


class Snapshot:
    def __init__(self, value, app):
        self.app = app
        self.boot = number(value.get("boot"), 1)
        self.age_ms = number(value.get("age_ms"))
        self.workers = objects(value.get("workers"))
        self.workers_valid = self.workers == value.get("workers")
        self.zombies = value.get("zombies")
        self.journal = value.get("journal")
        self.previous_absent = value.get("previous_present") is False

    @property
    def app_identity(self):
        return number(self.app.get("pid"), 2), number(self.app.get("start"), 1)

    def population(self, count):
        valid = (
            self.workers_valid
            and type(self.zombies) is list
            and type(self.journal) is list
            and None not in self.app_identity
            and self.boot is not None
        )
        evidence(
            "population",
            f"workers={count} zombies=0",
            f"workers={len(self.workers)} zombies={len(self.zombies) if valid else 'unknown'}",
            ok=valid and len(self.workers) == count and self.zombies == [],
        )


def find_plugin(inventory):
    return next(
        (item for item in objects(inventory.get("plugins")) if item.get("id") == fixture.OWNER), {}
    )


def verify_identity(process, callback):
    worker = process.workers[0]
    pid, parent = number(callback.get("pid"), 2), number(callback.get("parent"), 2)
    uid = number(callback.get("uid")), number(callback.get("euid"))
    app_pid = process.app_identity[0]
    app_uid = pair(process.app.get("uids"))
    same_uid = uid == app_uid == (10001, 10001)
    evidence(
        "identity",
        "worker!=app worker_parent=app same_uid=10001",
        f"worker={pid} parent={parent} app={app_pid} worker_uids={uid} app_uids={app_uid}",
        ok=pid is not None
        and pid == number(worker.get("pid"), 2)
        and pid != app_pid
        and parent == app_pid == number(worker.get("parent"), 2)
        and number(worker.get("start"), 1) is not None
        and same_uid,
    )


def verify_limits(app, callback):
    inherited = pair(app.get("address_space"), -1)
    cap = min([MAX_AS, *(limit for limit in inherited if limit not in (None, -1))])
    address_space = pair(callback.get("address_space"))
    files, core = pair(callback.get("files")), pair(callback.get("core"))
    parent_nice, nice = number(app.get("nice"), -20, 19), number(callback.get("nice"), -20, 19)
    expected_nice = None if parent_nice is None else min(parent_nice + 10, 19)
    evidence(
        "limits",
        f"AS=({cap}, {cap}) NOFILE=(64, 64) CORE=(0, 0) nice={expected_nice}",
        f"inherited_AS={inherited} AS={address_space} NOFILE={files} CORE={core} nice={nice}",
        ok=None not in inherited
        and cap > 0
        and address_space == (cap, cap)
        and files == (64, 64)
        and core == (0, 0)
        and nice == expected_nice
        and expected_nice is not None,
    )
    verify_oom(app, callback)


def verify_oom(app, callback):
    fallback = "oom_adjustment_unavailable"
    parent, oom = number(app.get("oom"), -1000, 1000), number(callback.get("oom"), -1000, 1000)
    diagnostic = callback.get("oom_diagnostic")
    if "oom_diagnostic" not in callback or diagnostic not in (None, fallback):
        diagnostic = "unknown"
    target = max(800, parent if parent is not None else 800)
    evidence(
        "oom",
        f"score>={target} or diagnostic={fallback}",
        f"app_score={parent} worker_score={oom} diagnostic={diagnostic}",
        ok=(diagnostic is None and oom is not None and oom >= target) or diagnostic == fallback,
    )


def verify_stop(grace, elapsed, state):
    grace = number(grace, 1)
    status = code(state.get("Status"), {"exited", "running", "dead", "restarting", "created"})
    pid, exit_code = number(state.get("Pid")), number(state.get("ExitCode"))
    oom = state.get("OOMKilled")
    clean = (status, pid, exit_code) == ("exited", 0, 0) and oom is False
    evidence(
        "shutdown",
        f"elapsed<={grace}s exited pid=0 exit=0 oom=false",
        f"elapsed={elapsed:.3f}s {status} pid={pid} exit={exit_code} oom={oom is True}",
        ok=grace is not None and elapsed <= grace and clean,
    )


def verify_empty(env, *, compose, docker):
    print(
        f"{PREFIX} empty: inspecting the ordinary boot before any plugin installation", flush=True
    )
    drill = Drill(env, compose, docker)
    drill.browser.login(env["APP_UI_TOKEN"])
    inventory = drill.inventory()
    empty = inventory.get("plugins") == [] and inventory.get("safe_mode") is False
    evidence("empty", "no installations normal_mode=true", f"normal_empty={empty}", ok=empty)
    drill.snapshot().population(0)


def verify(env, directory, *, compose, docker):
    print(f"{PREFIX} prepare: generating a local API-1 catalog for the app and helper", flush=True)
    try:
        override = fixture.prepare(directory)
    except (OSError, ValueError):
        raise RuntimeError(f"{PREFIX} could not generate the synthetic catalog") from None
    env = {
        **env,
        "COMPOSE_FILE": os.pathsep.join((env["COMPOSE_FILE"], str(override))),
        "HEALTHOS_PLUGIN_REGISTRY": fixture.REGISTRY,
    }
    drill = Drill(env, compose, docker)
    drill.command(
        "catalog-services",
        compose,
        "up",
        "--detach",
        "--no-deps",
        "--no-build",
        "plugin-migrations",
        "app",
    )
    drill.live()
    drill.browser.login(env["APP_UI_TOKEN"])
    initial = drill.snapshot()
    initial.population(0)
    drill.activate("install", "smoke-install", initial)
    first = drill.active(initial)

    worker = first.workers[0]
    drill.command("sigkill", compose, *PROBE, "kill", str(worker["pid"]), str(worker["start"]))
    crashed = drill.failure("worker_crashed", first)

    drill.activate("enable", "smoke-after-sigkill", crashed)
    second = drill.active(crashed)
    status, result = drill.browser.post(OWNER + "/exceed-address-space", {})
    evidence(
        "allocation",
        "HTTP 503 after allocation refusal",
        f"HTTP {status} detail={code(result.get('detail'))}",
        ok=status == 503,
    )
    limited = drill.failure("worker_limit", second)

    drill.activate("enable", "smoke-after-as-limit", limited)
    final = drill.active(limited)
    drill.command("mark-safe", compose, "exec", "-T", "app", "healthos", "plugin", "safe-mode")
    drill.stop()
    verify_safe(drill, final, env["APP_UI_TOKEN"])


def verify_safe(drill, final, token):
    drill.command("start-safe", drill.compose, "start", "app")
    drill.live()
    drill.browser.login(token)
    inventory = drill.inventory()
    process = drill.snapshot()
    process.population(0)
    route, _ = drill.browser.request(OWNER + "/probe")
    safe = inventory.get("safe_mode") is True
    plugin = find_plugin(inventory)
    same_release = plugin.get("current_version") == fixture.VERSION
    retained = plugin.get("state") == "active" and plugin.get("enabled") is True
    evidence(
        "safe-mode",
        "safe=true installed=true HTTP 404",
        f"safe={safe} installed={same_release} HTTP {route}",
        ok=safe and same_release and route == 404,
    )
    drill.core("safe-mode-core")
    stop_event = ["stop", final.workers[0]["pid"], final.app["pid"]]
    stopped = stop_event in process.journal[len(final.journal) :]
    no_new_import = process.journal == [*final.journal, stop_event]
    evidence(
        "shutdown-hook",
        "stop_recorded=true journal_matches=true release_active=true",
        f"stop_recorded={stopped} journal_matches={no_new_import} release_active={retained}",
        ok=stopped and no_new_import and retained,
    )
