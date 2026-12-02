"""Versioned, bounded JSON framing for the connected plugin worker channel."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from enum import StrEnum
from socket import socket
from time import monotonic
from typing import cast

from app.core.plugin_sdk_schema import (
    CALL_CONTEXT_VERSION,
    callback_schema_signature,
    sdk_schema_signature,
)
from app.core.plugin_wire_values import MAX_CHUNK, WireError, decode_bytes

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Payload = dict[str, Json]

VERSION = 1
MAX_FRAME = 128 * 1024
MAX_DEPTH = 32
MAX_NODES = 10_000
MAX_INT_BITS = 256
MAX_ID = (1 << 53) - 1
QUEUE_SIZE = 8
ROOT_CALL_LIMIT = 4
INNER_CALL_DEPTH = 2
_EPOCH = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class Kind(StrEnum):
    HELLO = "HELLO"
    ACCEPT = "ACCEPT"
    LOAD = "LOAD"
    REGISTERED = "REGISTERED"
    START = "START"
    STOP = "STOP"
    CALL = "CALL"
    SDK = "SDK"
    OK = "OK"
    ERR = "ERR"
    NEXT = "NEXT"
    DATA = "DATA"
    END = "END"
    CLOSE = "CLOSE"
    CANCEL = "CANCEL"
    CANCELLED = "CANCELLED"


class WorkerCode(StrEnum):
    CRASHED = "worker_crashed"
    TIMEOUT = "worker_timeout"
    LIMIT = "worker_limit"
    PROTOCOL = "worker_protocol"
    START_FAILED = "worker_start_failed"
    OUTCOME_UNKNOWN = "outcome_unknown"


class ReplyCode(StrEnum):
    CALLBACK_FAILED = "callback_failed"
    RUNTIME_CAPACITY = "runtime_capacity"
    RECURSIVE_CALL = "recursive_call"
    AMBIGUOUS_REQUEST_BODY = "ambiguous_request_body"
    AMBIGUOUS_RESPONSE_FRAMING = "ambiguous_response_framing"
    AMBIGUOUS_RESPONSE_HEADERS = "ambiguous_response_headers"
    ARCHIVE_BATCH_LIMIT = "archive_batch_limit"
    ARCHIVE_BODY_LIMIT = "archive_body_limit"
    ARCHIVE_CAPACITY = "archive_capacity"
    ARCHIVE_CHUNK_INTEGRITY = "archive_chunk_integrity"
    ARCHIVE_CHUNK_INVALID = "archive_chunk_invalid"
    ARCHIVE_DEVICE_INVALID = "archive_device_invalid"
    ARCHIVE_LEGACY_REFERENCE = "archive_legacy_reference"
    ARCHIVE_PAYLOAD_CONFLICT = "archive_payload_conflict"
    ARCHIVE_PROJECTION_UNAVAILABLE = "archive_projection_unavailable"
    ARCHIVE_QUERY_LIMIT = "archive_query_limit"
    ARCHIVE_READER_UNAVAILABLE = "archive_reader_unavailable"
    ARCHIVE_RECORD_CONFLICT = "archive_record_conflict"
    ARCHIVE_RECORD_FIELDS = "archive_record_fields"
    ARCHIVE_RECORD_UNKNOWN = "archive_record_unknown"
    ARCHIVE_REPLAY_DATE = "archive_replay_date"
    ARCHIVE_REPLAY_PAGE_LIMIT = "archive_replay_page_limit"
    ARCHIVE_REPLAY_RECORD_LIMIT = "archive_replay_record_limit"
    ARCHIVE_RESERVATION_REQUIRED = "archive_reservation_required"
    ARCHIVE_STREAM_ALREADY_USED = "archive_stream_already_used"
    ARCHIVE_STREAM_BUSY = "archive_stream_busy"
    ARCHIVE_STREAM_OWNER = "archive_stream_owner"
    ARCHIVE_STREAM_UNKNOWN = "archive_stream_unknown"
    ARCHIVE_TEXT_INVALID = "archive_text_invalid"
    ARCHIVE_TIMESTAMP_INVALID = "archive_timestamp_invalid"
    ARCHIVE_TRANSACTION_INACTIVE = "archive_transaction_inactive"
    ARCHIVE_TRANSACTION_UNAVAILABLE = "archive_transaction_unavailable"
    CALLBACK_TIMEOUT = "callback_timeout"
    CONFIGURATION_INVENTORY_CHANGED = "configuration_inventory_changed"
    CONFIGURATION_JOURNAL_UNAVAILABLE = "configuration_journal_unavailable"
    DELIVERY_CONFLICT = "delivery_conflict"
    DELIVERY_LEASE_EXPIRED = "delivery_lease_expired"
    DELIVERY_PAYLOAD_MISMATCH = "delivery_payload_mismatch"
    DELIVERY_UNAVAILABLE = "delivery_unavailable"
    DESTINATION_NOT_ENABLED = "destination_not_enabled"
    DESTINATION_REFUSED = "destination_refused"
    DESTINATION_UNAVAILABLE = "destination_unavailable"
    DNS_ADDRESS_LIMIT = "dns_address_limit"
    DNS_FAMILY_MISMATCH = "dns_family_mismatch"
    DNS_RESOLUTION_FAILED = "dns_resolution_failed"
    FORBIDDEN_ADDRESS = "forbidden_address"
    FORBIDDEN_RESPONSE_FRAMING = "forbidden_response_framing"
    FORBIDDEN_URL = "forbidden_url"
    HEALTH_DECLARATION_REQUIRED = "health_declaration_required"
    HISTORY_BUSY = "history_busy"
    HISTORY_QUOTA = "history_quota"
    IMPORT_CANCELLED = "import_cancelled"
    IMPORT_CLOSED = "import_closed"
    IMPORT_LEASE_LOST = "import_lease_lost"
    IMPORT_STALLED = "import_stalled"
    IMPORT_TRANSACTION = "import_transaction"
    INCOMPLETE_RESPONSE = "incomplete_response"
    INGRESS_UNAVAILABLE = "ingress_unavailable"
    INTAKE_CAPACITY = "intake_capacity"
    INVALID_CHUNK_FRAMING = "invalid_chunk_framing"
    INVALID_CURSOR = "invalid_cursor"
    INVALID_DEDUPE_KEY = "invalid_dedupe_key"
    INVALID_DELIVERY_KEY = "invalid_delivery_key"
    INVALID_DNS_ADDRESS = "invalid_dns_address"
    INVALID_HTTP_BUDGET = "invalid_http_budget"
    INVALID_HTTP_METHOD = "invalid_http_method"
    INVALID_METRIC_RESULT = "invalid_metric_result"
    INVALID_PLUGIN_STATEMENT = "invalid_plugin_statement"
    INVALID_PLUGIN_TRANSACTION = "invalid_plugin_transaction"
    INVALID_REF = "invalid_ref"
    INVALID_REQUEST_HEADERS = "invalid_request_headers"
    INVALID_REQUEST_JSON = "invalid_request_json"
    INVALID_RESPONSE_HEADERS = "invalid_response_headers"
    INVALID_RESPONSE_STATUS = "invalid_response_status"
    INVALID_SECRET_NAME = "invalid_secret_name"
    INVALID_SEND_REQUEST = "invalid_send_request"
    INVALID_WINDOW = "invalid_window"
    METRIC_INPUT_BUDGET = "metric_input_budget"
    METRIC_OUTPUT_BUDGET = "metric_output_budget"
    METRIC_WINDOW = "metric_window"
    MIXED_DEFINITION = "mixed_definition"
    NETWORK_DISABLED = "network_disabled"
    OPERATION_CANCELLED = "operation_cancelled"
    PEER_ADDRESS_MISMATCH = "peer_address_mismatch"
    PLUGIN_UNAVAILABLE = "plugin_unavailable"
    PLUGIN_WRITE_BUDGET = "plugin_write_budget"
    PROJECTION_BINDING = "projection_binding"
    PROJECTION_INVALID = "projection_invalid"
    PROJECTION_LEGACY_IDENTITY = "projection_legacy_identity"
    PROJECTION_REQUIRES_READ_COMMITTED = "projection_requires_read_committed"
    READ_CONTEXT_UNAVAILABLE = "read_context_unavailable"
    READER_SCOPE_UNSUPPORTED = "reader_scope_unsupported"
    RECORD_INVALID = "record_invalid"
    REDIRECT_OR_NOT_MODIFIED_REFUSED = "redirect_or_not_modified_refused"
    RESPONSE_DEADLINE = "response_deadline"
    RESPONSE_FRAMING_LIMIT = "response_framing_limit"
    RESPONSE_LIMIT = "response_limit"
    RESULT_CONFLICT = "result_conflict"
    SDK_PAYLOAD_BUDGET = "sdk_payload_budget"
    SDK_STREAM_REQUIRED = "sdk_stream_required"
    SDK_UNAVAILABLE = "sdk_unavailable"
    SECRET_UNAVAILABLE = "secret_unavailable"
    SEND_BUSY = "send_busy"
    SENDER_ORIGIN_UNAVAILABLE = "sender_origin_unavailable"
    SQL_EXECUTION_FAILED = "sql_execution_failed"
    SQL_PARAMETERS_INVALID = "sql_parameters_invalid"
    SQL_RESULT_BUDGET = "sql_result_budget"
    SQL_RESULT_COLUMNS = "sql_result_columns"
    SQL_RESULT_TYPE = "sql_result_type"
    SQL_STATEMENT_BUDGET = "sql_statement_budget"
    TRANSACTION_BUSY = "transaction_busy"
    CHECKOUT_UNAVAILABLE = "checkout_unavailable"
    TRANSACTION_CLOSED = "transaction_closed"
    TRANSACTION_IDLE = "transaction_idle"
    TRANSACTION_READONLY = "transaction_readonly"
    TRANSACTION_TIMEOUT = "transaction_timeout"
    TRANSPORT_FAILED = "transport_failed"
    UNDECLARED_SECRET = "undeclared_secret"
    UNEXPECTED_CONTENT_ENCODING = "unexpected_content_encoding"
    UNSUPPORTED_CONTRACT = "unsupported_contract"
    UNSUPPORTED_METRIC = "unsupported_metric"
    WEBHOOK_STREAM_UNSUPPORTED = "webhook_stream_unsupported"
    WINDOW_OUTSIDE_METRIC = "window_outside_metric"
    WRITE_BUDGET = "write_budget"
    CANDIDATE_INVALIDATED = "candidate_invalidated"
    SETUP_FAILED = "setup_failed"
    STARTUP_FAILED = "startup_failed"
    STOP_FAILED = "stop_failed"
    REGISTRATION_LIMIT = "registration_limit"
    INVALID_WORKER_STATE = "invalid_worker_state"
    INVALID_STREAM = "invalid_stream"
    INVALID_DOWNLOAD = "invalid_download"
    EXPORT_FAILED = "export_failed"
    EXPORT_LIMIT = "export_limit"
    STREAM_LIMIT = "stream_limit"
    IMPORT_BODY_FAILED = "import_body_failed"
    DECOMPRESSION_LIMIT = "decompression_limit"
    INVALID_IMPORT_SUMMARY = "invalid_import_summary"
    IMPORT_LIMIT_EXCEEDED = "import_limit_exceeded"
    IMPORT_PARSE_FAILED = "import_parse_failed"
    XML_STRUCTURE_LIMIT = "xml_structure_limit"
    XML_DECLARATION_REFUSED = "xml_declaration_refused"
    UPLOAD_LIMIT = "upload_limit"
    UNSUPPORTED_ENCODING = "unsupported_encoding"
    RECORD_LIMIT = "record_limit"
    PARSER_LEFT_INPUT = "parser_left_input"
    PARSER_IDLE_TIMEOUT = "parser_idle_timeout"
    INVALID_ZIP_ENTRY = "invalid_zip_entry"
    INVALID_ZIP = "invalid_zip"
    INVALID_XML = "invalid_xml"
    INVALID_REPLAY_RESULT = "invalid_replay_result"
    INVALID_IMPORT_STREAM = "invalid_import_stream"
    INVALID_GZIP = "invalid_gzip"
    ARCHIVE_MEMBER_REQUIRED = "archive_member_required"
    ARCHIVE_DIRECTORY_LIMIT = "archive_directory_limit"
    STREAM_UNSUPPORTED = "stream_unsupported"
    ROUTE_FAILED = "route_failed"
    INVALID_ROUTE_RESULT = "invalid_route_result"
    INVALID_DELIVERY = "invalid_delivery"
    INVALID_CALLBACK_OWNER = "invalid_callback_owner"
    SQL_EXPECTED_ONE_SCALAR = "sql_expected_one_scalar"
    ARCHIVE_QUERY_KIND = "archive_query_kind"
    ARCHIVE_QUERY_BYTES = "archive_query_bytes"
    ARCHIVE_QUERY_WINDOW = "archive_query_window"
    INVALID_PROGRESS = "invalid_progress"
    OUTCOME_UNKNOWN = "outcome_unknown"


class CallbackErrorFamily(StrEnum):
    HEALTH = "health"
    HISTORY = "history"
    HTTP = "http"
    SEND = "send"
    INGRESS = "ingress"


class CancelReason(StrEnum):
    CLIENT = "client_cancelled"
    SHUTDOWN = "shutdown"


class LimitDiagnostic(StrEnum):
    OOM_ADJUSTMENT_UNAVAILABLE = "oom_adjustment_unavailable"


TERMINALS = {
    Kind.HELLO: (Kind.ACCEPT,),
    Kind.LOAD: (Kind.REGISTERED, Kind.ERR),
    Kind.START: (Kind.OK, Kind.ERR),
    Kind.STOP: (Kind.OK, Kind.ERR),
    Kind.CALL: (Kind.OK, Kind.ERR),
    Kind.SDK: (Kind.OK, Kind.ERR),
    Kind.NEXT: (Kind.DATA, Kind.END, Kind.ERR),
    Kind.CLOSE: (Kind.OK, Kind.ERR),
    Kind.CANCEL: (Kind.CANCELLED,),
}
_HOST_REQUESTS = (Kind.LOAD, Kind.START, Kind.STOP, Kind.CALL)
_SHARED_REQUESTS = (Kind.NEXT, Kind.CLOSE, Kind.CANCEL)
HOST_REQUESTS = (*_HOST_REQUESTS, *_SHARED_REQUESTS)
WORKER_REQUESTS = (Kind.SDK, *_SHARED_REQUESTS)
NESTED_PARENTS = {
    Kind.CALL: (Kind.SDK,),
    Kind.SDK: (Kind.CALL, Kind.START, Kind.NEXT, Kind.CLOSE),
    Kind.NEXT: (Kind.CALL, Kind.SDK, Kind.NEXT, Kind.CLOSE),
    Kind.CLOSE: (Kind.CALL, Kind.SDK, Kind.NEXT, Kind.CLOSE),
}
NESTED_PARENTS[Kind.NEXT] += (Kind.LOAD,)

_HELLO_FIELDS = (
    "schema",
    "sdk",
    "build",
    "generation",
    "nonce",
    "archive",
    "manifest",
    "remaining_ms",
    "budget",
)
_FIELDS: dict[Kind, tuple[str, ...]] = {
    Kind.HELLO: _HELLO_FIELDS,
    Kind.ACCEPT: (*_HELLO_FIELDS, "limits"),
    Kind.START: (),
    Kind.STOP: (),
    Kind.CALL: ("interface", "callback", "slot", "args", "context", "remaining_ms"),
    Kind.SDK: ("op", "args"),
    Kind.OK: ("value",),
    Kind.ERR: ("code",),
    Kind.NEXT: ("stream", "offset"),
    Kind.DATA: ("offset", "raw_len", "base64"),
    Kind.END: ("total",),
    Kind.CLOSE: ("stream",),
    Kind.CANCEL: ("target", "reason"),
    Kind.CANCELLED: (),
}
_FIELDS.update({Kind.LOAD: ("offset",), Kind.REGISTERED: ("offset", "length", "raw_len", "base64")})
_OPTIONAL_FIELDS = {Kind.SDK: ("handle",), Kind.ERR: ("family",)}
_OPTIONAL_FIELDS[Kind.LOAD] = ("length",)
_ENVELOPE = ("v", "t", "id", "parent", "epoch", "p")
SCHEMA_DIGEST = hashlib.sha256(
    json.dumps(
        {
            "version": VERSION,
            "envelope": _ENVELOPE,
            "bounds": [MAX_FRAME, MAX_DEPTH, MAX_NODES, MAX_INT_BITS, MAX_ID, MAX_CHUNK],
            "payload_fields": _FIELDS,
            "optional_fields": _OPTIONAL_FIELDS,
            "terminals": TERMINALS,
            "nested": NESTED_PARENTS,
            "directions": [HOST_REQUESTS, WORKER_REQUESTS],
            "errors": list(ReplyCode),
            "callback_error_families": list(CallbackErrorFamily),
            "cancel_reasons": list(CancelReason),
            "limits": ["address_space", "files", "core", "nice", "diagnostic"],
            "credits": [QUEUE_SIZE, ROOT_CALL_LIMIT, INNER_CALL_DEPTH],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
).hexdigest()


REGISTERED_CONTRACT_VERSION = 3
_FRAME_SCHEMA_DIGEST = SCHEMA_DIGEST


def contract_digest() -> str:
    data = {
        "frames": _FRAME_SCHEMA_DIGEST,
        "sdk": sdk_schema_signature(),
        "call_context": CALL_CONTEXT_VERSION,
        "callback": callback_schema_signature(),
        "registered": REGISTERED_CONTRACT_VERSION,
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()


SCHEMA_DIGEST = contract_digest()


@dataclass(frozen=True, slots=True)
class Frame:
    kind: Kind
    id: int
    parent: int | None
    epoch: str = field(repr=False)
    payload: Payload = field(repr=False)
    received_at: float = field(default_factory=monotonic, repr=False, compare=False)

    def reply(self, kind: Kind, payload: Payload) -> Frame:
        return Frame(kind, self.id, self.parent, self.epoch, payload)


def is_integer(value: object, minimum: int = 0, maximum: int = MAX_ID) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _validate_payload(kind: Kind, payload: Payload) -> None:
    fields = _FIELDS.get(kind)
    optional = set(_OPTIONAL_FIELDS.get(kind, ()))
    if fields is not None and payload.keys() - optional != set(fields):
        raise WireError()
    match kind:
        case Kind.HELLO | Kind.ACCEPT:
            _validate_hello(kind, payload)
        case Kind.CALL:
            _validate_call(payload)
        case Kind.SDK:
            if (
                not _label(payload["op"])
                or not isinstance(payload["args"], dict)
                or ("handle" in payload and not is_integer(payload["handle"], 1))
            ):
                raise WireError()
        case Kind.ERR:
            if payload["code"] not in tuple(ReplyCode) or (
                "family" in payload and payload["family"] not in tuple(CallbackErrorFamily)
            ):
                raise WireError()
        case Kind.CANCEL:
            if not is_integer(payload["target"], 1) or payload["reason"] not in tuple(CancelReason):
                raise WireError()
        case Kind.NEXT | Kind.CLOSE | Kind.DATA | Kind.END:
            _validate_stream(kind, payload)


def _label(value: Json) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128


def _call_args(value: Json) -> bool:
    return isinstance(value, list) or (
        isinstance(value, dict)
        and value.keys() == {"stream", "encoding", "length"}
        and value["encoding"] == "json"
        and is_integer(value["stream"], 1)
        and is_integer(value["length"], 1)
    )


def _validate_call(payload: Payload) -> None:
    if (
        not _label(payload["interface"])
        or not _label(payload["slot"])
        or not is_integer(payload["callback"], 1)
        or not _call_args(payload["args"])
        or (payload["context"] is not None and not isinstance(payload["context"], dict))
        or not is_integer(payload["remaining_ms"], 1)
    ):
        raise WireError()


def _validate_hello(kind: Kind, payload: Payload) -> None:
    for key in ("schema", "archive", "manifest"):
        value = payload[key]
        if not isinstance(value, str) or not _DIGEST.fullmatch(value):
            raise WireError()
    nonce = payload["nonce"]
    if (
        not isinstance(nonce, str)
        or not _EPOCH.fullmatch(nonce)
        or not _label(payload["build"])
        or not is_integer(payload["sdk"], 1)
        or not is_integer(payload["generation"], 1)
        or not is_integer(payload["remaining_ms"], 1)
        or not _valid_budget(payload["budget"])
    ):
        raise WireError()
    if kind == Kind.ACCEPT:
        _validate_limits(payload["limits"])


def _validate_limits(value: Json) -> None:
    if not isinstance(value, dict) or value.keys() != {
        "address_space",
        "files",
        "core",
        "nice",
        "diagnostic",
    }:
        raise WireError()
    address_space = value["address_space"]
    if (
        (address_space is not None and not is_integer(address_space, 1, 768 * 1024**2))
        or not is_integer(value["files"], 1, 64)
        or not is_integer(value["core"], 0, 0)
        or not is_integer(value["nice"], -10, 20)
        or value["diagnostic"] not in (None, *LimitDiagnostic)
    ):
        raise WireError()


def budget_payload() -> Payload:
    return {"queue": QUEUE_SIZE, "root_calls": ROOT_CALL_LIMIT, "inner_depth": INNER_CALL_DEPTH}


def _valid_budget(value: Json) -> bool:
    expected = budget_payload()
    return (
        isinstance(value, dict)
        and value == expected
        and all(type(count) is int for count in value.values())
    )


def _validate_stream(kind: Kind, payload: Payload) -> None:
    for key in payload.keys() & {"stream", "offset", "total"}:
        if not is_integer(payload[key], int(key == "stream")):
            raise WireError()
    if kind == Kind.DATA:
        decode_bytes({"base64": payload["base64"], "raw_len": payload["raw_len"]})


def _as_frame(value: Json) -> Frame:
    if not isinstance(value, dict) or value.keys() != set(_ENVELOPE):
        raise WireError()
    ident, parent, epoch = value["id"], value["parent"], value["epoch"]
    kind, payload = value["t"], value["p"]
    if (
        not is_integer(value["v"], VERSION, VERSION)
        or not is_integer(ident, 1)
        or (parent is not None and not is_integer(parent, 1))
        or not isinstance(epoch, str)
        or not _EPOCH.fullmatch(epoch)
        or not isinstance(kind, str)
        or kind not in Kind
        or not isinstance(payload, dict)
    ):
        raise WireError()
    _validate_payload(Kind(kind), payload)
    return Frame(Kind(kind), cast(int, ident), cast(int | None, parent), epoch, payload)


def _scan_depth(text: str) -> None:
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise WireError()
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise WireError()


def _object(pairs: list[tuple[str, Json]]) -> Payload:
    result: Payload = {}
    for key, value in pairs:
        if key in result:
            raise WireError()
        result[key] = value
    return result


def _parse_int(token: str) -> int:
    if len(token.removeprefix("-")) > 78:
        raise WireError()
    return int(token)


def _reject_constant(_token: str) -> None:
    raise WireError()


def _string_size(value: str, remaining: int) -> int:
    if "\0" in value or len(value) > remaining:
        raise WireError()
    size = len(value.encode("utf-8"))
    if size > remaining:
        raise WireError()
    return size


def _validate_value(value: object) -> None:
    pending = [(value, 0)]
    seen = 0
    string_bytes = 0
    while pending:
        item, depth = pending.pop()
        seen += 1
        if seen + len(pending) > MAX_NODES:
            raise WireError()
        if type(item) is str:
            string_bytes += _string_size(item, MAX_FRAME - string_bytes)
        elif type(item) is int:
            if item.bit_length() > MAX_INT_BITS:
                raise WireError()
        elif type(item) is float:
            if not math.isfinite(item):
                raise WireError()
        elif type(item) is list or type(item) is dict:
            if depth == MAX_DEPTH:
                raise WireError()
            children = len(item) * (2 if isinstance(item, dict) else 1)
            if seen + len(pending) + children > MAX_NODES:
                raise WireError()
            if isinstance(item, dict):
                for key, child in item.items():
                    if type(key) is not str:
                        raise WireError()
                    pending.extend(((key, depth + 1), (child, depth + 1)))
            else:
                pending.extend((child, depth + 1) for child in cast(list[object], item))
        elif item is not None and type(item) is not bool:
            raise WireError()


def decode_frame(body: bytes) -> Frame:
    """Decode a body after checking its length prefix."""
    if not 0 < len(body) <= MAX_FRAME:
        raise WireError()
    try:
        text = body.decode("utf-8")
        _scan_depth(text)
        value = json.loads(
            text, object_pairs_hook=_object, parse_int=_parse_int, parse_constant=_reject_constant
        )
        _validate_value(value)
        return _as_frame(value)
    except (ValueError, UnicodeError):
        raise WireError() from None


def encode_frame(frame: Frame) -> bytes:
    value: Payload = {
        "v": VERSION,
        "t": frame.kind.value,
        "id": frame.id,
        "parent": frame.parent,
        "epoch": frame.epoch,
        "p": frame.payload,
    }
    try:
        _validate_value(value)
        _as_frame(value)
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeError:
        raise WireError() from None
    if len(body) > MAX_FRAME:
        raise WireError()
    return len(body).to_bytes(4, "big") + body


async def _read_exact(sock: socket, length: int, *, at_boundary: bool = False) -> bytes:
    data = bytearray()
    loop = asyncio.get_running_loop()
    while len(data) < length:
        portion = await loop.sock_recv(sock, length - len(data))
        if not portion:
            if at_boundary and not data:
                raise EOFError()
            raise WireError()
        data.extend(portion)
    return bytes(data)


async def read_frame(sock: socket) -> Frame:
    header = await _read_exact(sock, 4, at_boundary=True)
    length = int.from_bytes(header, "big")
    if not 0 < length <= MAX_FRAME:
        raise WireError()
    return decode_frame(await _read_exact(sock, length))
