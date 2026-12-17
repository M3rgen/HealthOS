"""Explicit, trusted local plugin execution using the host SDK's registration rules."""

from __future__ import annotations

import asyncio
import hashlib
import json as json_codec
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.metadata import version
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from app.cli.plugin_authoring import check_project
from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import InProcessDispatch, dispatch_for
from app.core.plugin_health_contract import Invocation
from app.core.plugin_http import validate_url
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_manifest import configuration_requirements, validate_settings
from app.core.plugin_metric_contract import prepare_result
from app.core.plugin_paths import pinned_project, read_project_file
from app.core.plugin_read_http import READ_BYTES, ReadSourceTarget, read_content_type
from app.core.plugin_result_evidence import (
    IssuedEvidence,
    evidence_refusal,
    holds_issued_evidence,
)
from app.core.plugin_sdk_transfer import encode_value
from app.core.plugin_sql_result import (
    SQL_BYTES,
    SQL_COLUMNS,
    SQL_ROWS,
    SqlError,
    SqlResult,
    sql_from_wire,
    sql_to_wire,
)
from app.core.plugin_validation import bounded_value
from app.core.plugin_versions import is_compatible
from app.core.plugin_wire_values import WireError
from app.services.dashboard_views.active_readers import ActiveReaderHost
from app.services.interpretation.metric_publication import civil_read_window
from app.services.interpretation.plugin_metrics import (
    MetricArchive,
    PluginMetricError,
    window_valid,
)
from app.services.operations.plugin_configuration_files import ordinary_secrets
from app.services.operations.plugin_loader import PrivateModules, setup_plugin
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_settings import PrivateSecrets
from app.services.synchronization.plugin_runtime import PluginRuntime
from app.services.umay.plugin_tools import plain
from app.services.umay.plugin_transfer import wire

from .archive import SyntheticArchive
from .health import SyntheticHealth, verify_metric


@dataclass(frozen=True)
class Response:
    body: bytes
    status_code: int = 200
    headers: Mapping | None = None

    def json(self):
        return json_codec.loads(self.body)


class MockHTTP:
    def __init__(self):
        self.responses = {}
        self.requests = []
        self.hosts = set()

    def respond(self, method, url, *, body=b"", status=200, headers=None):
        self.responses[(method.upper(), url)] = Response(body, status, dict(headers or {}))

    async def request(self, method, url, **options):
        try:
            validate_url(url, frozenset(self.hosts))
        except PluginHttpError:
            raise ValueError("undeclared_fixture_host") from None
        key = (method.upper(), url)
        if key not in self.responses:
            raise ValueError("no_mock_response")
        self.requests.append((method.upper(), url, deepcopy(options)))
        return self.responses[key]

    async def post(self, url, *, json):
        return await self.request("POST", url, json=json)


@dataclass
class MockApprovedRead:
    target: ReadSourceTarget
    responder: MockHTTP
    active: Callable[[], bool] | None = None
    single_request: bool = field(default=False, kw_only=True)
    _used: bool = field(default=False, init=False)

    async def request(self, method, url, **options):
        if self.active is not None and not self.active():
            raise PluginHttpError("network_disabled")
        if method != "GET":
            raise PluginHttpError("invalid_http_method")
        if options.keys() - {"headers", "body", "json", "idempotency_key"} or any(
            value is not None for value in options.values()
        ):
            raise PluginHttpError("invalid_request_headers")
        self.target.request_target(url)
        if self.single_request:
            if self._used:
                raise PluginHttpError("network_disabled")
            self._used = True
        key = (method, url)
        result = self.responder.responses.get(key)
        if result is None or result.status_code != 200:
            raise PluginHttpError("transport_failed")
        if len(result.body) > READ_BYTES:
            raise PluginHttpError("response_limit")
        self.responder.requests.append((method, url, {}))
        headers = {name.lower(): value for name, value in (result.headers or {}).items()}
        content_type = read_content_type(headers.get("content-type", ""))
        return Response(result.body, 200, {"content-type": content_type})


class Resources:
    def __init__(self, stack):
        self.stack = stack

    def add(self, resource, *, close):
        self.stack.push_async_callback(close)
        return resource


class SyntheticDatabase:
    def __init__(self):
        self.responses = {}

    def respond(self, statement, *, columns, rows, rowcount=None):
        columns, rows = tuple(columns), tuple(tuple(row) for row in rows)
        if len(columns) > SQL_COLUMNS or len(rows) > SQL_ROWS:
            raise SqlError("sql_result_budget")
        if any(len(row) != len(columns) for row in rows):
            raise SqlError("sql_result_type")
        try:
            data = sql_to_wire(SqlResult(columns, rows, rowcount))
            result = sql_from_wire(data)
        except (WireError, UnicodeError):
            raise SqlError("sql_result_type") from None
        if len(set(result.columns)) != len(result.columns):
            raise SqlError("sql_result_columns")
        try:
            encode_value(data, SQL_BYTES)
        except WireError:
            raise SqlError("sql_result_budget") from None
        self.responses[statement] = result

    @asynccontextmanager
    async def transaction(self, *, readonly=False):
        yield SimpleNamespace(execute=self._read) if readonly else self

    async def _read(self, statement, parameters):
        first = statement.split(maxsplit=1)
        if not first or ";" in statement:
            raise SqlError("invalid_plugin_statement")
        if first[0].upper() not in {"SELECT", "WITH"}:
            raise SqlError("transaction_readonly")
        return await self.execute(statement, parameters)

    async def execute(self, statement, parameters):
        if statement not in self.responses:
            raise ValueError("use_test_postgres_for_sql_transactions")
        return self.responses[statement]


class Jobs:
    def __init__(self, host):
        self.host = host
        self.ids = {}
        self.queue = []

    async def enqueue(self, local_id, *, dedupe_key):
        self.host.runtime.descriptor(self.host.plugin_id, "jobs", local_id)
        key = (self.host.plugin_id, local_id, dedupe_key)
        if key not in self.ids:
            self.ids[key] = sdk.OperationId(str(uuid4()))
            self.queue.append(key)
        return self.ids[key]


class Call(SimpleNamespace):
    def download(self, body, *, media_type, filename):
        return sdk.Download(body, media_type, filename)


class PluginHost:
    def __init__(self, temporary_root: Path, *, host_version=None):
        self.root, self.version = temporary_root, host_version or version("healthos")
        self.registry = PluginRegistry()
        self.runtime = PluginRuntime(self.registry.snapshot)
        self.http = MockHTTP()
        self._read_source = None
        self.db = SyntheticDatabase()
        self.jobs = Jobs(self)
        self.health = SyntheticHealth()
        self.archives = {}
        self.lifecycle = []
        self.plugin_id = None
        self.manifest = None
        self.loaded = None
        self.hooks = None
        self._stack = None
        self.secrets = None
        self.settings = {}

    @property
    def archive(self):
        if self.plugin_id is None:
            raise ValueError("plugin_not_loaded")
        return self.archives[self.plugin_id]

    def _modules(self, root, directory, entrypoint):
        top = entrypoint.split(":")[0].split(".")[0]
        tree = root / top
        inventory = {}
        candidates = tree.rglob("*") if tree.is_dir() else [root / (top + ".py")]
        total = 0
        for path in candidates:
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise ValueError("synthetic_project_symlink")
            if path.is_dir():
                inventory[name] = "directory"
            elif path.suffix == ".py":
                data = read_project_file(directory, name, sdk.DEFAULT_BUDGETS.code_file_bytes)
                total += len(data)
                inventory[name] = hashlib.sha256(data).hexdigest()
            if (
                len(inventory) > sdk.DEFAULT_BUDGETS.code_entries
                or total > sdk.DEFAULT_BUDGETS.code_uncompressed_bytes
            ):
                raise ValueError("synthetic_project_limit")
        return PrivateModules(root, directory, inventory, top)

    async def load(self, path, *, settings=None, secrets=None, safe_mode=False):
        await self.stop()
        if safe_mode:
            self.lifecycle.append("safe_mode")
            return self
        path = await asyncio.to_thread(Path(path).absolute)
        manifest = check_project(path)
        if not is_compatible(manifest["compatibility"], self.version):
            raise ValueError("incompatible_host")
        self.plugin_id = manifest["id"]
        self.manifest = manifest
        self.archives.setdefault(self.plugin_id, SyntheticArchive(self.plugin_id))
        self.settings = validate_settings(
            manifest.get(
                "settings_schema",
                {"type": "object", "properties": {}, "additionalProperties": False},
            ),
            settings or {},
        )
        self.secrets = PrivateSecrets(self.root, self.plugin_id, ordinary_secrets(manifest))
        for key, value in (secrets or {}).items():
            self.secrets.write(key, value, rotate=self.secrets.presence().get(key, False))
        if not configuration_requirements(
            manifest,
            self.settings,
            [k for k, present in self.secrets.presence().items() if present],
        ).ready:
            raise ValueError("missing_configuration")
        self.http.hosts = set(manifest["permissions"]["outbound_hosts"])
        async with AsyncExitStack() as stack:
            files = stack.enter_context(ExitStack())
            directory = files.enter_context(pinned_project(path))
            module, attribute = manifest["entrypoint"].split(":")
            modules = self._modules(path, directory, manifest["entrypoint"])
            modules.install(files)
            builder = RegistrationBuilder(
                manifest,
                settings=self.settings,
                resources=Resources(stack),
                work=self.runtime.work(self.plugin_id),
            )
            self.lifecycle.append("setup")
            async with self.runtime.startup(self.plugin_id):
                hooks = setup_plugin(modules, module, attribute, builder)
                registrations = replace(builder.seal(), dispatch=InProcessDispatch())
                if hooks is not None:
                    self.lifecycle.append("start")
                    await hooks.start()
            self.registry.publish(registrations)
            self.loaded, self.hooks, self._stack = registrations, hooks, stack.pop_all()
        return self

    async def stop(self):
        self._read_source = None
        if self.loaded is None:
            return
        plugin = self.loaded.plugin_id
        self.registry.withdraw(plugin)
        await self.runtime.drain(plugin)
        try:
            if self.hooks:
                self.lifecycle.append("stop")
                async with asyncio.timeout(sdk.DEFAULT_BUDGETS.shutdown_seconds):
                    await self.hooks.stop()
        finally:
            self.loaded, self.hooks = None, None
            if self._stack is not None:
                await self._stack.aclose()
                self._stack = None

    def call(self, **kwargs):
        if self.loaded is None:
            raise ValueError("plugin_not_loaded")
        values = dict(
            plugin_id=self.plugin_id,
            settings=MappingProxyType(deepcopy(self.settings)),
            path={},
            query={},
            json=None,
            body=b"",
            headers={},
            filename=None,
            archive=self.archive,
            db=self.db,
            secrets=self.secrets,
            work=self.runtime.work(self.plugin_id),
            http=self.http,
            jobs=self.jobs,
            metrics=self,
            operation=None,
        )
        return Call(**(values | kwargs))

    @asynccontextmanager
    async def _health_call(self, context, snapshot, *, window=None, issued=None, **kwargs):
        bounds = None if window is None else (window.start, window.stop)
        invocation = Invocation(self.plugin_id, id(snapshot), str(uuid4()), context, bounds)
        budget = (
            None if window is None else MetricArchive(self.archive, window, self.runtime.budgets)
        )
        health = self.health.bind(
            invocation, self.manifest["permissions"]["health_data"], budget=budget, issued=issued
        )
        try:
            yield self.call(health=health, archive=budget or self.archive, **kwargs)
        finally:
            health.ledger.close()

    async def read_daily(self, window: sdk.ReadWindow) -> list[sdk.DailyRead]:
        """Exercise the published daily reader selection with synthetic archive data."""
        if self.loaded is None:
            raise ValueError("plugin_not_loaded")

        def context(owner):
            return SimpleNamespace(
                plugin_id=self.plugin_id,
                settings=self.settings,
                archive=SimpleNamespace(query=self.archive.query, daily=self.archive.daily),
                db=self.db,
                work=self.runtime.work(owner),
            )

        host = ActiveReaderHost(self.runtime, context)
        return await host.snapshot().plugins.daily(window)

    async def request(self, method, path, *, json=None, headers=None):
        if self.loaded is None:
            return Response(b"{}", 404)
        target = urlsplit(path)
        if target.scheme or target.netloc or not path.startswith("/") or target.fragment:
            raise ValueError("local_route_required")
        parts = target.path.strip("/").split("/")
        for item in self.loaded.descriptors:
            if item.interface != "routes" or item.options["method"] != method.upper():
                continue
            route = item.options["path"].strip("/").split("/")
            if len(route) != len(parts) or any(
                a != b and not (a.startswith("{") and a.endswith("}"))
                for a, b in zip(route, parts, strict=True)
            ):
                continue
            captures = {a[1:-1]: b for a, b in zip(route, parts, strict=True) if a.startswith("{")}
            if item.options["input_schema"] is not None:
                args = {} if json is None else json
                if not isinstance(args, dict):
                    raise ValueError("invalid_arguments")
                json = validate_settings(plain(item.options["input_schema"]), args)
            async with self._health_call(
                "route",
                self.loaded,
                path=captures,
                query=dict(parse_qsl(target.query)),
                json=deepcopy(json),
                headers=dict(headers or {}),
            ) as call:
                if "read_source" in self.manifest and method.upper() in {"GET", "HEAD"}:
                    del call.http
                    if method == "GET" and self._read_source:
                        call.read_source_url = self._read_source.endpoint
                        call.http = MockApprovedRead(self._read_source, self.http)
                result = await self.runtime.call(
                    self.plugin_id, item.registration.callback, call, expected=self.loaded
                )

            return Response(json_codec.dumps(result, allow_nan=False).encode())
        return Response(b"{}", 404)

    def approve_read_source(self, endpoint):
        if self.loaded is None or "read_source" not in self.manifest:
            raise ValueError("read_source_not_declared")
        self._read_source = ReadSourceTarget.parse(endpoint)

    async def read_tool(self, local_id, arguments):
        """Invoke a registered read-effect tool with the synthetic read-only ports.

        For the same issued evidence and an otherwise valid plain-JSON result within the 64 KiB
        output budget, a result that echoes evidence this call's health reads issued (a member id
        or its digest, a set digest, a sleep session id; any letter case, also inside a longer
        string) is replaced by the host's fixed refusal ``plugin_result_evidence_refused``. The
        method returns that refusal, it does not raise: the caller's test checks the reply."""
        snapshot, item = self.runtime.descriptor(self.plugin_id, "umay", local_id)
        if item.registration.effect != "read":
            raise ValueError("read_tool_required")
        bounded_value(arguments, postgres=True)
        if (
            not isinstance(arguments, dict)
            or len(wire(arguments)) > self.runtime.budgets.json_input_bytes
        ):
            raise ValueError("invalid_arguments")
        args = validate_settings(
            plain(item.options["input_schema"]), json_codec.loads(wire(arguments))
        )
        issued = IssuedEvidence()
        async with (
            self.runtime.admit(self.plugin_id, expected=snapshot) as admission,
            self._health_call("read_tool", snapshot, issued=issued) as base,
        ):
            call = SimpleNamespace(
                plugin_id=base.plugin_id,
                settings=base.settings,
                archive=SimpleNamespace(query=base.archive.query, daily=base.archive.daily),
                db=SimpleNamespace(transaction=partial(self.db.transaction, readonly=True)),
                work=base.work,
                health=base.health,
            )
            target = self._read_source
            if target is not None:
                active = self.runtime.work_guard(self.plugin_id)
                call.read_source_url = target.endpoint
                call.http = MockApprovedRead(
                    target,
                    self.http,
                    lambda: active() and self._read_source is target,
                    single_request=True,
                )
            result = await dispatch_for(snapshot).umay(
                item.registration.callback, call, args, deadline=admission.deadline
            )
        bounded_value(result, postgres=True)
        output = wire(result)
        if len(output) > self.runtime.budgets.json_output_bytes:
            raise ValueError("tool_output_limit")
        if holds_issued_evidence(issued, output):
            return evidence_refusal()
        return json_codec.loads(output)

    async def run_job(self, local_id):
        snapshot, item = self.runtime.descriptor(self.plugin_id, "jobs", local_id)
        async with self._health_call("job", snapshot) as call:
            return await self.runtime.call(
                self.plugin_id,
                item.registration.callback,
                call,
                expected=snapshot,
                timeout_seconds=item.options["timeout_seconds"],
            )

    async def run_pending(self):
        while self.jobs.queue:
            owner, local, _ = self.jobs.queue.pop(0)
            if owner == self.plugin_id:
                await self.run_job(local)

    async def emit(self, event: sdk.SyncEvent):
        snapshot, item = self.runtime.descriptor(self.plugin_id, "events", "sync-completed")
        return await self.runtime.call(
            self.plugin_id, item.registration.callback, self.call(), event, expected=snapshot
        )

    async def metric(self, local_id, window):
        if isinstance(window, sdk.CivilWindow):
            window = civil_read_window(window, days=self.runtime.budgets.metric_days)
        window_valid(window, self.runtime.budgets)
        snapshot, item = self.runtime.descriptor(self.plugin_id, "metrics", local_id)
        async with self._health_call("metric", snapshot, window=window) as call:
            raw = await self.runtime.call(
                self.plugin_id, item.registration.callback, call, window, expected=snapshot
            )
            if call.health.budget.exhausted:
                raise PluginMetricError("metric_input_budget")
            if call.health.ledger.failure is not None:
                raise sdk.MetricHistoryError(call.health.ledger.failure)
            return verify_metric(
                raw,
                call=call,
                snapshot=snapshot,
                item=item,
                window=window,
                limit=self.runtime.budgets.json_output_bytes,
            )

    @staticmethod
    def result(**kwargs):
        return prepare_result(**kwargs)

    async def refresh(self, local_id, *, window=None):
        if window is None:
            now = datetime.now(UTC)
            window = sdk.ReadWindow(now - timedelta(days=1), now)
        await self.metric(local_id, window)

    async def history(self, local_id, *, window=None, limit=20, cursor=None, detail="full"):
        raise sdk.MetricHistoryError("read_context_unavailable")
