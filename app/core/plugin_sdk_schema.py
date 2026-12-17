"""Canonical request schemas shared by the SDK codecs and HELLO."""

from enum import StrEnum

LIVE_BYTE_STREAM_FIELDS = ("stream", "encoding", "limit")
READER_REGISTRATION_OPTIONAL = ("daily_metrics",)
LIVE_BYTE_STREAM_OPTIONAL_FIELDS = ("length",)


class Op(StrEnum):
    TX_OPEN = "tx.open"
    TX_EXECUTE = "tx.execute"
    TX_END = "tx.end"
    BATCH_OPEN = "batch.open"
    BATCH_APPEND = "batch.append_records"
    BATCH_PROJECT = "batch.project"
    BATCH_END = "batch.end"
    REPLAY_OPEN = "replay.open"
    REPLAY_NEXT = "replay.next"
    REPLAY_CLOSE = "replay.close"
    ARCHIVE_PAYLOAD = "archive.append_payload"
    ARCHIVE_STREAM = "archive.append_stream"
    ARCHIVE_RECORDS = "archive.append_records"
    ARCHIVE_DAILY = "archive.daily"
    ARCHIVE_QUERY = "archive.query"
    SECRETS_READ = "secrets.read"
    HTTP_REQUEST = "http.request"
    JOBS_ENQUEUE = "jobs.enqueue"
    METRICS_REFRESH = "metrics.refresh"
    METRICS_HISTORY = "metrics.history"
    HEALTH_DAILY = "health.daily"
    HEALTH_SLEEP = "health.sleep_sessions"
    HEALTH_COVERAGE = "health.coverage"
    OPERATION_PROGRESS = "operation.progress"
    OPERATION_PARSE = "operation.parse"
    CALL_RESULT = "callback.result"
    IMPORT_BODY = "import.body"
    DOWNLOAD = "download.open"
    EXPORT = "export.open"
    WORK_ACQUIRE = "work.acquire"
    WORK_RELEASE = "work.release"


_EMPTY: dict[str, str] = {}
_END = {"ok": "boolean"}
_READ = {"kind": "string", "window": "read_window"}
_HEALTH = {"window": "civil_window", "contract_version": "integer"}
HEALTH_READ_OPS = frozenset({Op.HEALTH_DAILY, Op.HEALTH_SLEEP, Op.HEALTH_COVERAGE})

# Fields are decoded before any host port sees them. Optional values have explicit nulls.
SDK_REQUEST_SCHEMA: dict[Op, dict[str, str]] = {
    Op.TX_OPEN: _EMPTY,
    Op.TX_EXECUTE: {"statement": "string", "parameters": "object"},
    Op.TX_END: _END,
    Op.BATCH_OPEN: {"transaction": "optional_handle"},
    Op.BATCH_APPEND: {"records": "raw_records"},
    Op.BATCH_PROJECT: {
        "kind": "projection_kind",
        "values": "projection_values",
        "record_id": "string",
        "key": "string",
    },
    Op.BATCH_END: _END,
    Op.REPLAY_OPEN: {
        "kind": "string",
        "since": "string",
        "transaction": "handle",
        "page_size": "integer",
    },
    Op.REPLAY_NEXT: _EMPTY,
    Op.REPLAY_CLOSE: _EMPTY,
    Op.ARCHIVE_PAYLOAD: {
        "body": "payload_body",
        "media_type": "string",
        "channel": "string",
        "headers": "optional_text_map",
    },
    Op.ARCHIVE_RECORDS: {"records": "raw_records"},
    Op.ARCHIVE_DAILY: _READ,
    Op.ARCHIVE_QUERY: {**_READ, "limit": "integer"},
    Op.SECRETS_READ: {"name": "string"},
    Op.HTTP_REQUEST: {
        "method": "string",
        "url": "string",
        "headers": "optional_text_map",
        "body": "optional_bytes",
        "json": "json",
        "idempotency_key": "optional_string",
    },
    Op.JOBS_ENQUEUE: {"local_id": "string", "dedupe_key": "string"},
    Op.METRICS_REFRESH: {"local_id": "string", "window": "optional_civil_window"},
    Op.METRICS_HISTORY: {
        "local_id": "string",
        "window": "optional_civil_window",
        "limit": "integer",
        "cursor": "optional_string",
        "detail": "history_detail",
    },
    Op.HEALTH_DAILY: {**_HEALTH, "metric": "string"},
    Op.HEALTH_SLEEP: _HEALTH,
    Op.HEALTH_COVERAGE: {**_HEALTH, "metric": "string"},
    Op.OPERATION_PROGRESS: {"stage": "string", "completed": "integer", "total": "optional_integer"},
    Op.ARCHIVE_STREAM: {"stream": "object", "media_type": "string", "channel": "string"},
    Op.OPERATION_PARSE: _EMPTY,
    Op.IMPORT_BODY: _EMPTY,
    Op.CALL_RESULT: {"transfer": "object"},
    Op.DOWNLOAD: {
        "stream": "object",
        "media_type": "string",
        "filename": "string",
        "buffered": "boolean",
    },
    Op.EXPORT: {
        "stream": "object",
        "media_type": "string",
        "filename": "string",
        "buffered": "boolean",
    },
    Op.WORK_ACQUIRE: _EMPTY,
    Op.WORK_RELEASE: _EMPTY,
}

# Additive request fields stay outside the required schema signed during HELLO.
SDK_OPTIONAL_REQUEST_SCHEMA = {Op.HEALTH_SLEEP: {"include_roles": "boolean"}}

STREAM_OPS = frozenset(
    {Op.ARCHIVE_STREAM, Op.OPERATION_PARSE, Op.IMPORT_BODY, Op.DOWNLOAD, Op.EXPORT, Op.CALL_RESULT}
)
HANDLE_OPS = frozenset(
    {
        Op.TX_EXECUTE,
        Op.TX_END,
        Op.BATCH_APPEND,
        Op.BATCH_PROJECT,
        Op.BATCH_END,
        Op.REPLAY_NEXT,
        Op.REPLAY_CLOSE,
        Op.WORK_RELEASE,
    }
)

CALL_FIELDS = ("settings", "path", "query", "headers", "json", "filename", "read_source_url")
CALL_CONTEXT_REQUIRED = ("plugin_id", "caps", "metrics_result", "metrics_window", "handles")
CALL_CONTEXT_OPTIONAL = (
    *CALL_FIELDS,
    "json_text",
    "body",
    "operation",
    "download",
    "archive_stream",
    "call_work",
)

CALL_CONTEXT_VERSION = 4

PARSE_STATUS_FIELDS = {
    "max_uncompressed_bytes": "integer",
    "max_input_bytes": "integer",
    "idle_seconds": "number",
    "progress": "number",
}

IMPORT_INGRESS_STATUSES = {
    "invalid_progress": 400,
    "archive_stream_already_used": 409,
    "import_cancelled": 409,
    "import_lease_lost": 409,
    "import_stalled": 408,
}
IMPORT_INGRESS_OPS = frozenset({Op.OPERATION_PROGRESS, Op.OPERATION_PARSE, Op.ARCHIVE_STREAM})


PARSER_ERROR_CODES = (
    "archive_directory_limit",
    "archive_member_required",
    "decompression_limit",
    "import_cancelled",
    "import_parse_failed",
    "invalid_gzip",
    "invalid_import_stream",
    "invalid_xml",
    "invalid_zip",
    "invalid_zip_entry",
    "parser_idle_timeout",
    "parser_left_input",
    "record_limit",
    "unsupported_encoding",
    "upload_limit",
    "xml_declaration_refused",
    "xml_structure_limit",
)

SEND_ERROR_CODES = (
    "delivery_conflict",
    "delivery_lease_expired",
    "delivery_payload_mismatch",
    "delivery_unavailable",
    "destination_not_enabled",
    "destination_refused",
    "destination_unavailable",
    "invalid_send_request",
    "send_busy",
    "sender_origin_unavailable",
)

CALLBACK_OBJECTS = {
    "http_json_result": {"http_json": "json_text"},
    "byte_stream": {
        **dict(zip(LIVE_BYTE_STREAM_FIELDS, ("id", "bytes", "byte_count"), strict=True)),
        **{f"{field}?": "byte_count" for field in LIVE_BYTE_STREAM_OPTIONAL_FIELDS},
    },
    "finite_transfer": {"stream": "id", "encoding": "json|bytes", "length": "byte_count"},
    "replay_page": {"stream": "id", "encoding": "records", "limit": "byte_count"},
    "read_window": {
        "start": "instant",
        "stop": "instant",
        "timezone": "string",
        "metrics": "tuple[string]",
        "sources": "tuple[string]",
    },
    "selection": {
        "start_date": "date",
        "end_date": "date",
        "timezone": "string",
        "metrics": "tuple[string]",
        "sources": "tuple[string]",
    },
    "sync_event": {"id": "string", "source": "string", "window": "read_window", "counts": "counts"},
    "import_summary": {
        "status": "complete|partial",
        "records": "count",
        "new": "count",
        "rows": "count",
        "skipped": "count",
        "invalid": "count",
    },
    "metric_envelope": {
        "kind": "dict|metric|prepared",
        "data": "json_text",
        "tuples?": "field_names",
    },
    "metric_result": {
        "value": "number|null",
        "unit": "string",
        "method_version": "string",
        "evidence": "tuple[string]",
        "uncertainty": "string|null",
        "missing_reason": "string|null",
    },
    "prepared_result": {
        "schema": "string",
        "value": "number|null",
        "inputs": "tuple[ref]",
        "parameters": "object",
        "uncertainty": "code|null",
        "missing_reason": "code|null",
    },
    "archive_bounds": {"earliest": "date|null", "latest": "date|null"},
    "daily": {"days": "map[date,map[metric,daily_value]]", "step_hours": "list[number|null]|null"},
    "daily_value": {
        "value": "number|null",
        "source": "string",
        "provider": "string",
        "sleep_assumptions": "tuple[string]",
        "definition?": "hrv_ms:RMSSD|SDNN;spo2:daily_average|mean_distinct_timestamps",
    },
    "heart_rate": {
        "samples": "list[tuple[instant,number,string]]",
        "summary_source": "string|null",
        "resolve_minutes": "boolean",
        "activity_windows": "list[tuple[instant,instant]]",
        "activity_source": "string|null",
    },
    "workout": {
        "id": "string",
        "exercise_type": "string|null",
        "start_time": "instant",
        "end_time": "instant",
        "duration_seconds": "number|null",
        "calories_kcal": "number|null",
        "distance_meters": "number|null",
        "source_code": "string",
        "provider": "string",
        "has_track?": "boolean",
    },
    "availability": {
        "source": "string",
        "provider": "string",
        "available": "boolean",
        "bounds": "archive_bounds",
        "reason": "empty|disabled|unavailable|null",
    },
    "candidate_key": {"source": "string", "provider": "string", "record_id": "string"},
    "source_candidate": {
        "identity": "string",
        "provider": "string",
        "source": "string",
        "values": "object",
        "start_time": "instant|null",
        "end_time": "instant|null",
    },
    "device_candidate": {
        "identity": "candidate_key",
        "name": "string",
        "previous_names": "tuple[string]",
        "model": "string|null",
        "form_factor": "watch|phone|tablet|other",
        "first_import": "instant|null",
        "last_import": "instant|null",
        "last_data": "instant|null",
        "channels": "tuple[string]",
        "record_counts": "counts",
    },
    "device_merge": {
        "primary": "candidate_key",
        "members": "tuple[candidate_key]",
        "providers": "tuple[string]",
        "last_data": "instant|null",
    },
    "workout_selection": {
        "selected": "tuple[candidate_key]",
        "secondary": "tuple[candidate_key]",
        "holders": "tuple[tuple[candidate_key,candidate_key]]",
    },
    "reader_tuple": {"items": "array"},
    "operation": {"id": "string", "cancelled": "boolean"},
    "borrowed_handles": {"transaction?": "handle", "batch?": "handle"},
    "archived_record": {
        "key": "string",
        "kind": "string",
        "body": "json",
        "record_id": "string",
        "provider": "string",
        "source": "string",
        "content_hash": "string",
        "payload_id?": "string",
        "channel?": "string",
        "source_name?": "string",
        "device?": "object",
        "start_time?": "instant",
        "end_time?": "instant",
        "source_timezone?": "string",
    },
}

CALLBACK_SCHEMA = {
    "routes": ((), "json|http_json_result|download"),
    "exporters": (("selection",), "download"),
    "sources": ((), "json"),
    "normalizers": (("batch_handle", "replay_page"), "count"),
    "readers.daily": (("read_window",), "reader_sequence[daily]"),
    "readers.heart_rate": (("read_window",), "heart_rate"),
    "readers.workouts": (("read_window",), "reader_sequence[workout]"),
    "readers.archive_bounds": (("read_window",), "archive_bounds"),
    "readers.devices": (("read_window",), "reader_sequence[device_candidate]"),
    "readers.availability": (("read_window",), "availability"),
    "readers.merge_devices": (
        ("reader_sequence[device_candidate]",),
        "reader_sequence[device_merge]",
    ),
    "readers.duplicate_policy": (("reader_sequence[source_candidate]",), "workout_selection"),
    "readers.source_match": (("reader_sequence[source_candidate]",), "workout_selection"),
    "jobs": ((), "null"),
    "events": (("sync_event",), "null"),
    "imports": (("import.body", "context.operation"), "import_summary"),
    "webhooks": (("context.body",), "import_summary"),
    "senders": (("selection",), "null"),
    "metrics": (("read_window",), "metric_envelope"),
    "umay": (("object",), "json"),
}

READER_RESULT_ITEMS = {
    "daily": 50_000,
    "workouts": 50_000,
    "devices": 50_000,
    "merge_devices": 50_000,
    "heart_rate": 300_000,
    "duplicate_policy": 50_000,
    "source_match": 50_000,
}


def callback_schema_signature() -> dict:
    return {
        "callbacks": CALLBACK_SCHEMA,
        "objects": CALLBACK_OBJECTS,
        "context_required": CALL_CONTEXT_REQUIRED,
        "context_optional": CALL_CONTEXT_OPTIONAL,
        "context_types": {
            "json": "json",
            "json_text": "http_json_text",
            "body": "inline_bytes|finite_transfer",
            "operation": "operation|null",
            "handles": "borrowed_handles",
        },
        "parser_errors": PARSER_ERROR_CODES,
        "import_ingress_errors": IMPORT_INGRESS_STATUSES,
        "send_errors": SEND_ERROR_CODES,
        "reader_result_items": READER_RESULT_ITEMS,
        "reader_registration_optional": READER_REGISTRATION_OPTIONAL,
        "reader_sequence": "list|reader_tuple",
    }


def sdk_schema_signature() -> dict:
    signature = {
        op.value: {
            "args": SDK_REQUEST_SCHEMA.get(op),
            "handle": op in HANDLE_OPS,
            "stream": op in STREAM_OPS,
        }
        for op in Op
    }
    signature[Op.OPERATION_PARSE.value]["result"] = PARSE_STATUS_FIELDS
    return signature
