"""Execute a registered callback using explicit wire arguments and results."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from typing import cast, get_args

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import (
    BODY_LIMIT,
    DOWNLOAD_LIMIT,
    IMPORT_LIMIT,
    ByteReader,
    ByteSourceFailure,
    ByteStreamProtocolError,
    StreamFailure,
    close_bytes,
)
from app.core.plugin_callback_readers import (
    device_candidates_in,
    event_in,
    reader_out,
    source_candidates_in,
)
from app.core.plugin_callback_records import pull_records, record_page
from app.core.plugin_callback_values import (
    CALL_VALUE_LIMIT,
    count,
    http_json_in,
    http_result_out,
    json_reply,
    metric_out,
    public_json,
    selection_in,
    summary_in,
)
from app.core.plugin_health_contract import HealthErrorCode
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_metric_contract import HistoryErrorCode
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import CheckoutUnavailable, Op, SdkError
from app.core.plugin_sdk_schema import PARSER_ERROR_CODES
from app.core.plugin_sdk_transfer import encode_value, inline, is_transfer, pull_bytes, pull_value
from app.core.plugin_sdk_values import archived_in, exact, window_in
from app.core.plugin_wire import CallbackErrorFamily, Frame, Json, Kind, Payload, ReplyCode
from app.core.plugin_wire_values import WireError, decode_bytes
from app.plugin_sdk_remote_transport import Remote
from app.services.operations.plugin_process_watch import RequestScope, Response
from app.services.operations.plugin_registry import POLICIES, CallbackAddress
from app.services.providers.plugin_import_limits import ImportParseError

_HEALTH_CODES = get_args(HealthErrorCode)
_HISTORY_CODES = get_args(HistoryErrorCode)
_SQL_CODES = frozenset(code for code in ReplyCode if code.value.startswith("sql_")) | {
    ReplyCode.INVALID_PLUGIN_STATEMENT,
    ReplyCode.TRANSACTION_CLOSED,
    ReplyCode.TRANSACTION_READONLY,
    ReplyCode.TRANSACTION_TIMEOUT,
}


def error(code: ReplyCode) -> Response:
    return Response(Kind.ERR, {"code": code.value})


def _arguments(address: CallbackAddress, args: list[Json], call: object) -> tuple:
    interface, slot = address.interface, address.slot
    if interface in ("routes", "jobs", "sources", "imports") and not args:
        return ()
    if interface == "webhooks" and not args:
        return (exact(bytes, getattr(call, "body", None)),)
    if interface == "normalizers" and len(args) == 2:
        batch = getattr(call, "borrowed_batch", None)
        if args[0] is None and batch is not None:
            return batch, [archived_in(row) for row in exact(list, args[1])]
        return args[0], exact(list, args[1])
    if len(args) != 1:
        raise WireError()
    value = args[0]
    if slot == "merge_devices":
        return (device_candidates_in(value),)
    if slot in POLICIES:
        return (source_candidates_in(value),)
    if interface in ("readers", "metrics"):
        return (window_in(value),)
    if interface == "events":
        return (event_in(value),)
    if interface == "webhooks":
        return (decode_bytes(value),)
    if interface in ("senders", "exporters"):
        return (selection_in(value),)
    if interface == "umay":
        return (exact(dict, value),)
    raise WireError()


def _result(address: CallbackAddress, value: object) -> Json:
    match address.interface:
        case "readers":
            return reader_out(address.slot, value)
        case "normalizers":
            return count(value)
        case "webhooks" | "imports":
            return cast(Json, summary_in(value))
        case "metrics":
            return metric_out(value)
        case "routes" | "umay":
            return public_json(value)
        case "sources":
            return json_reply(value)
        case "jobs" | "events" | "senders":
            return None
        case _:
            raise WireError()


def _parser_error(args: tuple) -> ReplyCode:
    if len(args) == 1 and type(args[0]) is str and args[0] in PARSER_ERROR_CODES:
        return ReplyCode(args[0])
    return ReplyCode.IMPORT_PARSE_FAILED


def _domain_error(exc: Exception) -> ReplyCode | None:
    if isinstance(exc, CheckoutUnavailable):
        return ReplyCode.CHECKOUT_UNAVAILABLE
    if type(exc) in (sdk.HealthReadError, sdk.MetricHistoryError):
        code = getattr(exc, "code", None)
        allowed = _HEALTH_CODES if type(exc) is sdk.HealthReadError else _HISTORY_CODES
        if type(code) is str and code in allowed:
            return ReplyCode(code)
    if isinstance(exc, sdk.SqlError) and len(exc.args) == 1:
        code = exc.args[0]
        if type(code) is str and code in _SQL_CODES:
            return ReplyCode(code)
    if type(exc) is StreamFailure and type(exc.code) is ReplyCode:
        return exc.code
    if isinstance(exc, sdk.ImportLimitExceeded):
        return ReplyCode.IMPORT_LIMIT_EXCEEDED
    if type(exc) is ImportParseError:
        return _parser_error(exc.args)
    if isinstance(exc, SdkError) and len(exc.args) == 1:
        code = exc.args[0]
        if type(code) is str and code in ReplyCode:
            return ReplyCode(code)
    return None


def _callback_error(interface: str, exc: Exception | None = None) -> ReplyCode:
    if isinstance(exc, StreamFailure):
        return exc.code
    if isinstance(exc, CheckoutUnavailable):
        return ReplyCode.CHECKOUT_UNAVAILABLE
    if interface == "routes":
        return ReplyCode.ROUTE_FAILED
    if interface == "exporters":
        return ReplyCode.EXPORT_FAILED
    if exc is not None:
        if code := _domain_error(exc):
            return code
        if interface == "webhooks" and isinstance(exc, (ValueError, TypeError)):
            return ReplyCode.INVALID_DELIVERY
    return ReplyCode.CALLBACK_FAILED


def _typed_failure(interface: str, remote: Remote | None, exc: Exception) -> Response:
    if (
        remote is not None
        and interface != "routes"
        and not (interface == "webhooks" and isinstance(exc, IngressError))
    ):
        family = {
            sdk.HealthReadError: CallbackErrorFamily.HEALTH,
            sdk.MetricHistoryError: CallbackErrorFamily.HISTORY,
            PluginHttpError: CallbackErrorFamily.HTTP,
            SendError: CallbackErrorFamily.SEND,
            IngressError: CallbackErrorFamily.INGRESS,
        }.get(type(exc))
        code = exc.args[0] if exc.args else None
        if family is not None and type(code) is str and code in ReplyCode:
            return Response(Kind.ERR, {"code": code, "family": family.value})
    return error(_callback_error(interface, exc))


def _result_error(interface: str) -> ReplyCode:
    return {
        "routes": ReplyCode.INVALID_ROUTE_RESULT,
        "webhooks": ReplyCode.INVALID_IMPORT_SUMMARY,
        "metrics": ReplyCode.INVALID_METRIC_RESULT,
        "imports": ReplyCode.INVALID_IMPORT_SUMMARY,
        "exporters": ReplyCode.INVALID_DOWNLOAD,
        "normalizers": ReplyCode.INVALID_REPLAY_RESULT,
    }.get(interface, ReplyCode.CALLBACK_FAILED)


async def _once(body: bytes):
    if body:
        yield body


async def _download(remote: Remote, interface: str, result: sdk.Download) -> None:
    body = result.body
    if (
        not isinstance(result.media_type, str)
        or not isinstance(result.filename, str)
        or not isinstance(body, (bytes, AsyncIterator))
    ):
        await close_bytes(body)
        raise StreamFailure(ReplyCode.INVALID_DOWNLOAD)
    length = len(body) if isinstance(body, bytes) else None
    if length is not None and length > DOWNLOAD_LIMIT:
        raise StreamFailure(ReplyCode.EXPORT_LIMIT)
    await remote.send_bytes(
        Op.DOWNLOAD if interface == "routes" else Op.EXPORT,
        _once(body) if isinstance(body, bytes) else body,
        DOWNLOAD_LIMIT,
        length=length,
        media_type=str.__str__(result.media_type),
        filename=str.__str__(result.filename),
        buffered=length is not None,
    )


async def _download_result(interface: str, remote: Remote, result: sdk.Download) -> Response:
    try:
        await _download(remote, interface, result)
    except ByteSourceFailure:
        return error(_callback_error(interface))
    except (SdkError, StreamFailure) as exc:
        code = _domain_error(exc)
        if code in (ReplyCode.INVALID_STREAM, ReplyCode.SDK_PAYLOAD_BUDGET):
            code = ReplyCode.INVALID_DOWNLOAD
        elif code is ReplyCode.STREAM_LIMIT:
            code = ReplyCode.EXPORT_LIMIT
        elif code is ReplyCode.EXPORT_FAILED and interface == "routes":
            code = ReplyCode.ROUTE_FAILED
        return error(code or _callback_error(interface))
    return Response(Kind.OK, {"value": None})


async def _encode_result(
    address: CallbackAddress, remote: Remote | None, result: object
) -> Response:
    data = (
        http_result_out(result)
        if remote is not None and address.interface == "routes"
        else _result(address, result)
    )
    if remote is not None and not inline(Kind.OK, {"value": data}):
        try:
            encoded = encode_value(data, CALL_VALUE_LIMIT)
        except WireError:
            if address.interface == "readers":
                raise StreamFailure(ReplyCode.SDK_PAYLOAD_BUDGET) from None
            raise
        await remote.send_value(encoded)
        data = None
    return Response(Kind.OK, {"value": data})


async def _call_arguments(
    scope: RequestScope,
    address: CallbackAddress,
    factory: Callable[[RequestScope, Mapping[str, object]], object] | None,
    remote: Remote | None,
) -> tuple[tuple, ByteReader | None]:
    async def pull(kind: Kind, payload: Payload) -> Frame:
        return await scope.request(kind, payload, deadline=scope.deadline)

    raw = scope.frame.payload["args"]
    if is_transfer(raw):
        raw = await pull_value(raw, CALL_VALUE_LIMIT, pull)
    context = scope.frame.payload["context"]
    if is_transfer(context):
        context = await pull_value(context, CALL_VALUE_LIMIT, pull)
    is_policy = address.slot in POLICIES
    if (context is None) != is_policy:
        raise WireError()
    call = None
    if not is_policy:
        if factory is None:
            raise SdkError("sdk_unavailable")
        fields = dict(exact(dict, context))
        body = fields.get("body")
        if is_transfer(body):
            fields["body"] = await pull_bytes(body, BODY_LIMIT, pull)
        if "json_text" in fields:
            if "json" in fields:
                raise WireError()
            fields["json"] = http_json_in(fields.pop("json_text"), request=True)
        call = factory(scope, fields)
    raw = exact(list, raw)
    if address.interface == "normalizers" and len(raw) == 2 and record_page(raw[1]):
        batch = getattr(call, "borrowed_batch", None)
        if raw[0] is not None or batch is None:
            raise WireError()
        return (call, batch, await pull_records(raw[1], pull)), None
    args = _arguments(address, raw, call)
    if address.interface == "imports" and remote is not None:
        reader = ByteReader(await remote.request(Op.IMPORT_BODY), IMPORT_LIMIT, remote.pull)
        return (call, reader, getattr(call, "operation", None)), reader
    return (args if is_policy else (call, *args)), None


async def _close_input(reader: ByteReader | None, remote: Remote | None) -> None:
    task = asyncio.current_task()
    if reader is None or remote is None or not remote.is_active() or not task or task.cancelling():
        return
    try:
        await reader.aclose()
    except StreamFailure as exc:
        if exc.code is not ReplyCode.IMPORT_BODY_FAILED:
            raise
        # The host retained the original source failure and will raise it at delivery.


async def dispatch(
    scope: RequestScope,
    address: CallbackAddress,
    callback: Callable,
    call_factory: Callable[[RequestScope, Mapping[str, object]], object] | None,
    remote: Remote | None = None,
) -> Response:
    interface = address.interface
    if remote is None and interface in ("imports", "exporters"):
        return error(ReplyCode.STREAM_UNSUPPORTED)
    try:
        args, incoming = await _call_arguments(scope, address, call_factory, remote)
    except ByteStreamProtocolError:
        raise
    except (SdkError, StreamFailure) as exc:
        return error(_domain_error(exc) or ReplyCode.CALLBACK_FAILED)
    except (WireError, ValueError, TypeError, AttributeError):
        return error(ReplyCode.CALLBACK_FAILED)

    try:
        result = callback(*args) if address.slot in POLICIES else await callback(*args)
    except asyncio.CancelledError:
        if scope.cancellation is not None or scope.channel.done.done():
            raise
        return error(_callback_error(interface))
    except (ByteStreamProtocolError, MemoryError):
        raise
    except Exception as exc:
        # Author code is the exception boundary. Only the closed vocabulary leaves the worker.
        return _typed_failure(interface, remote, exc)
    finally:
        await _close_input(incoming, remote)

    if isinstance(result, sdk.Download) and interface in ("routes", "exporters"):
        if remote is None:
            return error(ReplyCode.STREAM_UNSUPPORTED)
        return await _download_result(interface, remote, result)
    if interface == "exporters":
        return error(ReplyCode.INVALID_DOWNLOAD)
    try:
        return await _encode_result(address, remote, result)
    except (SdkError, StreamFailure) as exc:
        return error(_callback_error(interface, exc))
    except sdk.MetricHistoryError as exc:
        return _typed_failure(interface, remote, exc)
    except (WireError, ValueError, TypeError, OverflowError, AttributeError, RecursionError):
        return error(_result_error(interface))
