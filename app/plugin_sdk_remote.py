"""Worker-side API-1 call factory. The host owns every external effect."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from time import monotonic
from types import SimpleNamespace
from typing import Any, TypedDict, Unpack

from app.core import plugin_sdk as sdk
from app.core import plugin_sdk_values as values
from app.core.plugin_metric_contract import prepare_result
from app.core.plugin_operation_errors import IngressError
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_schema import (
    CALL_CONTEXT_OPTIONAL,
    CALL_CONTEXT_REQUIRED,
    CALL_FIELDS,
    Op,
)
from app.core.plugin_wire import Payload
from app.core.plugin_wire_values import WireError
from app.plugin_sdk_remote_archive import (
    RemoteArchive,
    RemoteBatch,
    RemoteDatabase,
    RemoteTransaction,
)
from app.plugin_sdk_remote_transport import Remote

_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="plugin-sdk")
_WORK_SLOTS = asyncio.Semaphore(4)
_HEALTH_OPS = frozenset({Op.HEALTH_DAILY, Op.HEALTH_SLEEP, Op.HEALTH_COVERAGE})


class HttpRequestOptions(TypedDict, total=False):
    headers: Mapping[str, str] | None
    body: bytes | None
    json: sdk.JsonValue
    idempotency_key: str | None


class _RemoteHttp:
    def __init__(self, remote: Remote):
        self.remote = remote

    async def request(
        self, method: str, url: str, **options: Unpack[HttpRequestOptions]
    ) -> sdk.HttpResponse:
        args: HttpRequestOptions = {
            "headers": None,
            "body": None,
            "json": None,
            "idempotency_key": None,
        }
        if options.keys() - args.keys():
            raise TypeError("invalid_http_options")
        args.update(options)
        return await self.remote.request(Op.HTTP_REQUEST, method=method, url=url, **args)

    async def post(self, url: str, *, json: sdk.JsonValue) -> sdk.HttpResponse:
        return await self.request("POST", url, json=json)


class RemoteWork:
    def __init__(self, remote: Remote):
        self.remote = remote

    async def run[T](self, function: Callable[..., T], *args: Any) -> T:
        async with _WORK_SLOTS:
            ident = await self.remote.request(Op.WORK_ACQUIRE)
            try:
                invocation = partial(copy_context().run, partial(function, *args))
                future = asyncio.get_running_loop().run_in_executor(_WORKERS, invocation)
                return await _wait_for_work(future)
            finally:
                if self.remote.is_active():
                    await self.remote.request(Op.WORK_RELEASE, ident)


async def _wait_for_work[T](future: asyncio.Future[T]) -> T:
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # Keep the lease until the thread returns or the process is reaped.
        while not future.done():
            try:
                await asyncio.wait((future,))
            except asyncio.CancelledError:
                continue
        if not future.cancelled():
            future.exception()
        raise


class _RemoteOperation:
    def __init__(self, remote: Remote, descriptor: Payload):
        self.remote = remote
        self.id = sdk.OperationId(values.exact(str, descriptor["id"]))
        self._cancelled = values.exact(bool, descriptor["cancelled"])
        self._host_progress: int | float | None = None
        self._parsing = 0

    @property
    def cancelled(self) -> bool:
        return self._cancelled or not self.remote.is_active()

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise SdkError("operation_cancelled")

    async def progress(self, *, stage: str, completed: int, total: int | None = None) -> None:
        self.check_cancelled()
        try:
            await self.remote.request(
                Op.OPERATION_PROGRESS, stage=stage, completed=completed, total=total
            )
            if self._parsing:
                status = await self.remote.request(Op.OPERATION_PARSE)
                self._observe_progress(status["progress"])
        except (IngressError, SdkError) as exc:
            if exc.args[0] in ("import_cancelled", "import_lease_lost", "import_stalled"):
                self._cancelled = True
            raise

    def _observe_progress(self, stamp: object) -> None:
        if type(stamp) is not float and type(stamp) is not int:
            raise WireError()
        current = stamp
        if self._host_progress is None:
            self._host_progress = current
        elif current > self._host_progress:
            self._host_progress = current
            self.remote.last_write_progress = monotonic()

    async def parse(
        self,
        chunks: AsyncIterator[bytes],
        parser: Callable,
        consume: Callable,
        *,
        encoding: str = "raw",
        member: str | None = None,
    ) -> int:
        from app.services.providers.plugin_import_limits import ParseLimits
        from app.services.providers.plugin_import_parsing import ImportStream, parse_import

        limits = await self.remote.request(Op.OPERATION_PARSE)
        self._observe_progress(limits.pop("progress"))
        self._parsing += 1
        try:
            return await parse_import(
                ImportStream(chunks, encoding=encoding, member=member),
                self,
                parser,
                consume,
                work=RemoteWork(self.remote),
                limits=ParseLimits(**limits),
                write_progress=lambda: self.remote.last_write_progress,
            )
        finally:
            self._parsing -= 1


def _metrics(remote: Remote, caps: frozenset[Op], context: Payload) -> SimpleNamespace:
    out = SimpleNamespace()

    async def refresh(local_id: str, *, window: sdk.CivilWindow | None = None) -> None:
        await remote.request(Op.METRICS_REFRESH, local_id=local_id, window=window)

    async def history(
        local_id: str,
        *,
        window: sdk.CivilWindow | None = None,
        limit: int = 20,
        cursor: str | None = None,
        detail: sdk.HistoryDetail = "full",
    ) -> sdk.HistoryPage:
        return await remote.request(
            Op.METRICS_HISTORY,
            local_id=local_id,
            window=window,
            limit=limit,
            cursor=cursor,
            detail=detail,
        )

    def result(
        *,
        value: int | float | None,
        inputs: tuple[str, ...],
        parameters: Mapping[str, bool | int | float],
        missing_reason: sdk.ResultCode | None = None,
        uncertainty: sdk.ResultCode | None = None,
    ) -> sdk.PreparedResult:
        if not remote.is_active() or context["metrics_result"] == "read_context_unavailable":
            raise sdk.MetricHistoryError("read_context_unavailable")
        if context["metrics_result"] == "health_declaration_required":
            raise sdk.MetricHistoryError("health_declaration_required")
        return prepare_result(
            value=value,
            inputs=inputs,
            parameters=parameters,
            missing_reason=missing_reason,
            uncertainty=uncertainty,
        )

    if Op.METRICS_REFRESH in caps:
        if context["metrics_window"]:
            out.refresh = refresh
        else:

            async def basic_refresh(local_id: str) -> None:
                await refresh(local_id)

            out.refresh = basic_refresh
    if Op.METRICS_HISTORY in caps:
        out.history = history
    if context["metrics_result"] is not None:
        out.result = result
    return out


class _RemoteHealth:
    def __init__(self, remote: Remote):
        self.remote = remote

    async def daily(
        self, metric: sdk.DailyMetric, *, window: sdk.CivilWindow, contract_version: int = 1
    ):
        return await self.remote.request(
            Op.HEALTH_DAILY, metric=metric, window=window, contract_version=contract_version
        )

    async def sleep_sessions(
        self, *, window: sdk.CivilWindow, contract_version: int = 1, include_roles: bool = False
    ):
        if include_roles is False:
            return await self.remote.request(
                Op.HEALTH_SLEEP, window=window, contract_version=contract_version
            )
        return await self.remote.request(
            Op.HEALTH_SLEEP,
            window=window,
            contract_version=contract_version,
            include_roles=include_roles,
        )

    async def coverage(
        self, metric: sdk.HealthMetric, *, window: sdk.CivilWindow, contract_version: int = 1
    ):
        return await self.remote.request(
            Op.HEALTH_COVERAGE, metric=metric, window=window, contract_version=contract_version
        )


def _archive(remote: Remote, caps: frozenset[Op], context: Payload, body: bytes) -> SimpleNamespace:
    source = RemoteArchive(remote, body)
    out = SimpleNamespace()
    for op, name in (
        (Op.ARCHIVE_PAYLOAD, "append_payload"),
        (Op.ARCHIVE_RECORDS, "append_records"),
        (Op.ARCHIVE_DAILY, "daily"),
        (Op.ARCHIVE_QUERY, "query"),
        (Op.REPLAY_OPEN, "replay"),
        (Op.BATCH_OPEN, "batch"),
    ):
        if op in caps:
            setattr(out, name, getattr(source, name))
    if context.get("archive_stream") is True:
        out.append_stream = source.append_stream
    return out


def _ports(remote: Remote, caps: frozenset[Op], context: Payload, body: bytes) -> dict[str, object]:
    ports: dict[str, object] = {}

    async def secret(name: str) -> str | None:
        return await remote.request(Op.SECRETS_READ, name=name)

    async def enqueue(local_id: str, *, dedupe_key: str) -> sdk.OperationId:
        return await remote.request(Op.JOBS_ENQUEUE, local_id=local_id, dedupe_key=dedupe_key)

    if Op.TX_OPEN in caps:
        ports["db"] = RemoteDatabase(remote)
    if Op.SECRETS_READ in caps:
        ports["secrets"] = SimpleNamespace(read=secret)
    if Op.HTTP_REQUEST in caps:
        http = _RemoteHttp(remote)
        ports["http"] = (
            SimpleNamespace(request=http.request) if "read_source_url" in context else http
        )
    if Op.JOBS_ENQUEUE in caps:
        ports["jobs"] = SimpleNamespace(enqueue=enqueue)
    if Op.WORK_ACQUIRE in caps and context.get("call_work", True) is True:
        ports["work"] = RemoteWork(remote)
    if caps & _HEALTH_OPS:
        ports["health"] = _RemoteHealth(remote)
    if caps & {Op.METRICS_REFRESH, Op.METRICS_HISTORY} or context["metrics_result"] is not None:
        ports["metrics"] = _metrics(remote, caps, context)
    archive = _archive(remote, caps, context, body)
    if vars(archive):
        ports["archive"] = archive
    return ports


def remote_call(
    scope: Any,
    context: Mapping[str, object],
    *,
    nested_handler: Any = None,
    active: Callable[[], bool] | None = None,
    transport: Remote | None = None,
) -> object:
    """Construct the worker callback view from an opaque CALL context descriptor."""
    raw = values.fields(dict(context), CALL_CONTEXT_REQUIRED, CALL_CONTEXT_OPTIONAL)
    try:
        caps = frozenset(values.array(Op, raw["caps"]))
    except ValueError:
        raise WireError() from None
    remote = transport or Remote(scope, nested_handler=nested_handler, active=active)
    body = raw.get("body", b"")
    if not isinstance(body, bytes):
        body = values.bytes_in(body)
    data = {key: values.frozen(raw[key]) for key in CALL_FIELDS if key in raw and key != "json"}
    if "json" in raw:
        data["json"] = values.plain(raw["json"])
    if "read_source_url" in raw:
        if Op.HTTP_REQUEST not in caps:
            raise WireError()
        data["read_source_url"] = values.exact(str, raw["read_source_url"])
    data["plugin_id"] = sdk.PluginId(values.exact(str, raw["plugin_id"]))
    if "body" in raw:
        data["body"] = body
    if "operation" in raw:
        operation = raw["operation"]
        data["operation"] = (
            None
            if operation is None
            else _RemoteOperation(remote, values.fields(operation, ("id", "cancelled")))
        )
    if raw.get("download") is True:
        data["download"] = sdk.Download
    handles = values.fields(raw["handles"], (), ("batch", "transaction"))
    if "batch" in handles:
        data["borrowed_batch"] = RemoteBatch(remote, values.exact(int, handles["batch"]))
    if "transaction" in handles:
        data["borrowed_transaction"] = RemoteTransaction(
            remote, values.exact(int, handles["transaction"])
        )
    return SimpleNamespace(**data, **_ports(remote, caps, raw, body))
