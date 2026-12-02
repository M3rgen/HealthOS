"""Static host capability table and value-free SDK diagnostics."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from app.core import plugin_sdk as sdk
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_schema import (
    HANDLE_OPS,
    IMPORT_INGRESS_OPS,
    IMPORT_INGRESS_STATUSES,
    SEND_ERROR_CODES,
    Op,
)
from app.core.plugin_wire import CallbackErrorFamily, Kind, ReplyCode
from app.services.archive.plugin_payloads import PluginArchiveError
from app.services.interpretation.plugin_metrics import PluginMetricError
from app.services.operations.plugin_configuration_files import PluginSettingsError
from app.services.operations.plugin_process_watch import Response
from app.services.operations.plugin_sending import DeliveryHttp
from app.services.synchronization.plugin_runtime import PluginRuntimeError

type HostPort = Callable[..., Awaitable[Any]]
type WorkLease = Callable[[], AbstractAsyncContextManager[None]]

_PORTS = (
    ("secrets", "read", Op.SECRETS_READ),
    ("http", "request", Op.HTTP_REQUEST),
    ("jobs", "enqueue", Op.JOBS_ENQUEUE),
    ("metrics", "refresh", Op.METRICS_REFRESH),
    ("metrics", "history", Op.METRICS_HISTORY),
    ("health", "daily", Op.HEALTH_DAILY),
    ("health", "sleep_sessions", Op.HEALTH_SLEEP),
    ("health", "coverage", Op.HEALTH_COVERAGE),
    ("archive", "append_payload", Op.ARCHIVE_PAYLOAD),
    ("archive", "append_records", Op.ARCHIVE_RECORDS),
    ("archive", "daily", Op.ARCHIVE_DAILY),
    ("archive", "query", Op.ARCHIVE_QUERY),
    ("operation", "progress", Op.OPERATION_PROGRESS),
)
DATABASE_PORTS = frozenset(
    {
        Op.SECRETS_READ,
        Op.JOBS_ENQUEUE,
        Op.METRICS_REFRESH,
        Op.METRICS_HISTORY,
        Op.HEALTH_DAILY,
        Op.HEALTH_SLEEP,
        Op.HEALTH_COVERAGE,
        Op.ARCHIVE_DAILY,
        Op.ARCHIVE_QUERY,
        Op.ARCHIVE_PAYLOAD,
        Op.ARCHIVE_RECORDS,
        Op.OPERATION_PROGRESS,
    }
)
DB_COMMANDS = (
    DATABASE_PORTS
    | (HANDLE_OPS - {Op.WORK_RELEASE})
    | {
        Op.TX_OPEN,
        Op.ARCHIVE_STREAM,
        Op.BATCH_OPEN,
        Op.REPLAY_OPEN,
    }
)
_WRITE_PORTS = frozenset(
    {
        Op.ARCHIVE_PAYLOAD,
        Op.ARCHIVE_RECORDS,
        Op.JOBS_ENQUEUE,
        Op.METRICS_REFRESH,
        Op.OPERATION_PROGRESS,
    }
)


def writable_ports(call: object) -> frozenset[Op]:
    http = getattr(call, "http", None)
    return _WRITE_PORTS | {Op.HTTP_REQUEST} if isinstance(http, DeliveryHttp) else _WRITE_PORTS


PORT_ERRORS = (
    sdk.SqlError,
    sdk.HealthReadError,
    sdk.MetricHistoryError,
    PluginHttpError,
    PluginArchiveError,
    IngressError,
    PluginMetricError,
    PluginSettingsError,
    PluginRuntimeError,
    SendError,
    SdkError,
)


def error_reply(code: ReplyCode) -> Response:
    return Response(Kind.ERR, {"code": code.value})


_FIELD_ERRORS = {
    "archive_query_kind": ((Op.ARCHIVE_QUERY,), PluginArchiveError),
    "archive_query_bytes": ((Op.ARCHIVE_QUERY,), PluginArchiveError),
    "archive_query_window": ((Op.ARCHIVE_QUERY, Op.ARCHIVE_DAILY), PluginArchiveError),
    "invalid_progress": ((Op.OPERATION_PROGRESS,), IngressError),
}


def port_error(error: BaseException, *, op: Op | None = None, typed: bool = False) -> Response:
    # Never serialize exception formatting or payloads supplied by a service.
    code = error.args[0] if error.args and type(error.args[0]) is str else None
    if code in _FIELD_ERRORS:
        allowed_ops, error_type = _FIELD_ERRORS[code]
        if op not in allowed_ops or not isinstance(error, error_type):
            return error_reply(ReplyCode.CALLBACK_FAILED)
    try:
        reply = ReplyCode(code)
    except ValueError:
        reply = ReplyCode.CALLBACK_FAILED
    if typed and (family := _port_error_family(op, error, reply)) is not None:
        return Response(Kind.ERR, {"code": reply.value, "family": family.value})
    return error_reply(reply)


def _port_error_family(
    op: Op | None, error: BaseException, code: ReplyCode
) -> CallbackErrorFamily | None:
    if op is Op.HTTP_REQUEST and isinstance(error, SendError) and code.value in SEND_ERROR_CODES:
        return CallbackErrorFamily.SEND
    if (
        op in IMPORT_INGRESS_OPS
        and isinstance(error, IngressError)
        and IMPORT_INGRESS_STATUSES.get(code.value) == error.status_code
    ):
        return CallbackErrorFamily.INGRESS
    return None


def bind_ports(call: object) -> dict[Op, HostPort]:
    result = {}
    for field, method, op in _PORTS:
        port = getattr(getattr(call, field, None), method, None)
        if callable(port):
            result[op] = port
    return result
