"""Bounded non-executing decoding and the closed schema vocabulary used by API 1.

No reference is fetched. Only local definitions in the two released schemas are supported.
Unsupported schema keywords fail closed rather than silently diverging from the contract.
"""

import json
import math
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Never

from app.core.plugin_types import ProjectionOutput, ProjectionValues

if sys.platform != "win32":  # POSIX-only; Windows hosts still import the app (installer tests)
    import resource

MANIFEST_BYTES = 64 * 1024
INDEX_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 32
MAX_STRING_BYTES = 8 * 1024
MAX_COLLECTION = 10_000
MAX_INTEGER_BITS = 256
PROJECTION_NODES = 10_000
PROJECTION_BYTES = 1024 * 1024
RECEIVER_HEADERS = frozenset(
    {
        "automation-name",
        "automation-id",
        "automation-aggregation",
        "automation-period",
        "session-id",
        "content-type",
        "user-agent",
    }
)


def receiver_headers(headers: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Strip credentials and retain bounded private descriptive archive evidence."""
    result = {}
    for name, value in headers:
        key = name.lower()
        if key not in RECEIVER_HEADERS:
            continue
        result.setdefault(key, value[:255])
    return result


PROJECTION_UNITS = {
    "steps": "count",
    "distance": "m",
    "energy_expenditure": "kcal",
    "heart_rate": "bpm",
    "resting_heart_rate": "bpm",
    "heart_rate_variability": "ms",
    "oxygen_saturation": "percent",
    "respiratory_rate": "breaths/min",
    "vo2_max": "ml/kg/min",
    "weight": "kg",
    "temperature": "degC",
}
SLEEP_NUMBERS = frozenset(
    {
        "duration_seconds",
        "deep_sleep_seconds",
        "light_sleep_seconds",
        "rem_sleep_seconds",
        "awake_seconds",
        "efficiency",
    }
)
PROJECTION_VALUE_COLUMNS = {
    "steps": (20, 3),
    "distance": (18, 5),
    "energy_expenditure": (18, 5),
    "heart_rate": (10, 3),
    "resting_heart_rate": (10, 3),
    "heart_rate_variability": (12, 4),
    "oxygen_saturation": (8, 4),
    "respiratory_rate": (10, 4),
    "vo2_max": (12, 4),
    "weight": (12, 5),
    "temperature": (10, 4),
    "scalar_metrics": (24, 8),
}
PROJECTION_OTHER_COLUMNS = {
    **dict.fromkeys(SLEEP_NUMBERS - {"efficiency"}, (14, 3)),
    "efficiency": (8, 3),
    "calories_kcal": (14, 4),
    "distance_meters": (16, 4),
}
PROJECTION_TEXT_WIDTHS = {
    ("scalar_metrics", "metric_type"): 128,
    ("scalar_metrics", "unit"): 64,
    ("temperature", "metric_type"): 128,
    ("respiratory_rate", "metric_type"): 128,
    ("vo2_max", "metric_type"): 64,
    ("exercise_sessions", "exercise_type"): 128,
}


def projection_text(value: Any, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and "\x00" not in value
        and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    )


def validate_projection_output(output: ProjectionOutput) -> None:
    """Validate normalized wire values; row preparation and provenance belong to the host."""
    values = output.values
    if not all(projection_text(value, 512) for value in (output.key, output.record_id)):
        fail("projection_identity")
    kinds = {*PROJECTION_UNITS, "sleep_sessions", "exercise_sessions", "scalar_metrics"}
    vocabulary = ProjectionValues.__annotations__
    if (
        not isinstance(values, dict)
        or not isinstance(output.kind, str)
        or output.kind not in kinds
        or len(values) > len(vocabulary)
    ):
        fail("projection_fields")
    fields = {"start_time", "end_time", "value", "unit"}
    if output.kind in {"scalar_metrics", "temperature", "respiratory_rate", "vo2_max"}:
        fields.add("metric_type")
    elif output.kind == "heart_rate_variability":
        fields.add("metrics")
    elif output.kind == "sleep_sessions":
        fields = {"start_time", "end_time", "stage", *SLEEP_NUMBERS}
    elif output.kind == "exercise_sessions":
        fields = {
            "start_time",
            "end_time",
            "exercise_type",
            "duration_seconds",
            "calories_kcal",
            "distance_meters",
            "metrics",
            "scalar_summary",
            "activity_summary",
        }
    if output.kind == "scalar_metrics":
        fields.add("attributes")
    if any(key not in vocabulary or key not in fields for key in values):
        fail("projection_fields")
    validate_projection_fields(output, fields)


def validate_projection_fields(output: ProjectionOutput, fields: set[str]) -> None:
    values: dict = dict(output.values)
    intervals = output.kind in {"sleep_sessions", "exercise_sessions"}
    required = {"start_time", "end_time"} if intervals else {"start_time", "value", "unit"}
    if output.kind in {"steps", "distance", "energy_expenditure"}:
        required.add("end_time")
    if output.kind == "scalar_metrics":
        required.add("metric_type")
    if output.kind == "heart_rate_variability" and "value" not in values:
        required = {"start_time", "metrics"}
        validate_sdnn(values.get("metrics"))
    if required - values.keys():
        fail("projection_required")
    for key, value in values.items():
        validate_projection_value(key, value, kind=output.kind)
    bounded_value(
        {
            "key": output.key,
            "record_id": output.record_id,
            "values": {
                key: value.isoformat() if isinstance(value, datetime) else value
                for key, value in values.items()
            },
        },
        postgres=True,
        budget=ValueBudget(PROJECTION_NODES, PROJECTION_BYTES),
    )
    if output.kind == "heart_rate_variability" and "metrics" in values:
        validate_sdnn(values["metrics"])
    if "end_time" in values and values["end_time"].astimezone(UTC) < values[
        "start_time"
    ].astimezone(UTC):
        fail("projection_interval")
    unit = PROJECTION_UNITS.get(output.kind)
    if unit is not None and values.get("unit", unit) != unit:
        fail("projection_unit")
    if output.kind == "oxygen_saturation" and not 0 <= values["value"] <= 100:
        fail("projection_range")
    if "stage" in fields and values.get("stage") not in {
        "awake",
        "asleep",
        "core",
        "deep",
        "rem",
        "in_bed",
        "unknown",
        "night",
    }:
        fail("projection_stage")


def validate_sdnn(metrics: Any) -> None:
    if not isinstance(metrics, dict):
        fail("projection_summary")
    validate_projection_number(metrics.get("sdnn_ms"))


def validate_projection_number(value: Any, column: tuple[int, int] | None = None) -> None:
    if type(value) not in (int, float) or isinstance(value, float) and not math.isfinite(value):
        fail("projection_number")
    if type(value) is int and value.bit_length() > MAX_INTEGER_BITS:
        fail("projection_range")
    if column is not None:
        precision, scale = column
        maximum = Decimal("9" * (precision - scale) + "." + "9" * scale)
        magnitude = abs(value) if type(value) is int else Decimal(str(value)).copy_abs()
        if magnitude > maximum:
            fail("projection_range")


def validate_projection_value(key: str, value: Any, *, kind: str) -> None:
    nullable = SLEEP_NUMBERS if kind == "sleep_sessions" else set()
    if kind == "scalar_metrics":
        nullable = {"value", "unit"}
    elif kind == "exercise_sessions":
        nullable = {"calories_kcal", "distance_meters"}
    if key in nullable and value is None:
        return
    if key.endswith("_time"):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            fail("projection_time")
    elif key == "value":
        validate_projection_number(value, PROJECTION_VALUE_COLUMNS[kind])
    elif key in PROJECTION_OTHER_COLUMNS:
        validate_projection_number(value, PROJECTION_OTHER_COLUMNS[key])
    elif key in {"metrics", "scalar_summary", "activity_summary", "attributes"}:
        if not isinstance(value, dict):
            fail("projection_summary")
    elif not projection_text(value, PROJECTION_TEXT_WIDTHS.get((kind, key), 512)):
        fail("projection_string")


class PluginValidationError(ValueError):
    """Diagnostics are fixed codes, never candidate text, values or paths."""


def fail(code: str) -> Never:
    raise PluginValidationError(code)


def utc_timestamp(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        fail("invalid_utc_timestamp")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise PluginValidationError("invalid_utc_timestamp") from None


@dataclass
class ValueBudget:
    nodes: int = 100_000
    bytes: int = INDEX_BYTES

    def charge(self, size: int, *, nodes: int = 1) -> None:
        self.nodes -= nodes
        self.bytes -= size
        if self.nodes < 0:
            fail("node_limit")
        if self.bytes < 0:
            fail("value_bytes_limit")


def bounded_value(
    value: Any,
    depth: int = 0,
    *,
    postgres: bool = False,
    budget: ValueBudget | None = None,
    normalize_numbers: bool = False,
) -> Any:
    budget = ValueBudget() if budget is None else budget
    # Two punctuation bytes per node conservatively cover containers/separators.
    budget.charge(2)
    if depth > MAX_DEPTH:
        fail("depth_limit")
    if isinstance(value, dict | list):
        if len(value) > MAX_COLLECTION:
            fail("collection_limit")
        container: Any = value
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            if isinstance(value, dict):
                if not isinstance(key, str):
                    fail("invalid_json_key")
                bounded_value(key, depth + 1, postgres=postgres, budget=budget)
            checked = bounded_value(
                item,
                depth + 1,
                postgres=postgres,
                budget=budget,
                normalize_numbers=normalize_numbers,
            )
            if normalize_numbers:
                container[key] = checked
    else:
        if normalize_numbers and type(value) is Decimal:
            value = json_number(value)
        charge_scalar(value, budget, postgres=postgres)
    return value


def charge_scalar(value: Any, budget: ValueBudget, *, postgres: bool = False) -> None:
    if isinstance(value, str):
        if postgres and "\x00" in value:
            fail("projection_string")
        try:
            if len(value) > MAX_STRING_BYTES or len(value.encode("utf-8")) > MAX_STRING_BYTES:
                fail("string_limit")
            budget.charge(len(json.dumps(value, ensure_ascii=False).encode("utf-8")), nodes=0)
        except UnicodeError:
            raise PluginValidationError("invalid_utf8") from None
    elif type(value) is int:
        if value.bit_length() > MAX_INTEGER_BITS:
            fail("integer_limit")
        budget.charge(len(str(value)), nodes=0)
    elif type(value) is float:
        if not math.isfinite(value):
            fail("non_finite_number")
        budget.charge(len(repr(value)), nodes=0)
    elif type(value) is Decimal and not postgres:
        finite_float(value)
        budget.charge(len(str(value)), nodes=0)
    elif value is None or type(value) is bool:
        budget.charge(5, nodes=0)
    else:
        fail("non_json_value")


def finite_float(value: Decimal) -> float:
    if not value.is_finite():
        fail("non_finite_number")
    result = float(value)
    if not math.isfinite(result):
        fail("non_finite_number")
    return result


def bounded_integer(token: str) -> int:
    if len(token.lstrip("-")) > 78:
        fail("integer_limit")
    value = int(token)
    if value.bit_length() > MAX_INTEGER_BITS:
        fail("integer_limit")
    return value


def bounded_decimal(token: str) -> Decimal:
    if len(token) > 128:
        fail("number_token_limit")
    return Decimal(token)


def json_number(value: Decimal) -> int | Decimal:
    if not value.is_finite():
        fail("non_finite_number")
    if value == value.to_integral_value():
        if value and value.adjusted() >= 78:
            fail("integer_limit")
        return int(value)
    return value


def settings_json_values(value: Any) -> Any:
    """Keep validated settings bounds and defaults intact through JSON storage."""
    if isinstance(value, Decimal):
        converted = finite_float(value)
        if Decimal(str(converted)) != value:
            fail("setting_number_precision")
        return converted
    if isinstance(value, list):
        return [settings_json_values(item) for item in value]
    if isinstance(value, dict):
        return {key: settings_json_values(item) for key, item in value.items()}
    return value


DOCUMENT_SECONDS = 5
DOCUMENT_MEMORY_BYTES = 256 * 1024 * 1024
# ASCII escaping may triple UTF-8 length. Exact decimals carry a small wire tag.
DOCUMENT_OUTPUT_BYTES = 3 * INDEX_BYTES + 2 * 1024 * 1024
DECIMAL_WIRE_KEY = "\ud800"  # An unpaired surrogate can never occur in a checked key.
DOCUMENT_ERRORS = frozenset(
    {
        "collection_limit",
        "depth_limit",
        "document_limit",
        "document_worker_limit",
        "duplicate_json_key",
        "integer_limit",
        "invalid_document",
        "invalid_json_key",
        "invalid_utf8",
        "node_limit",
        "non_finite_number",
        "non_json_value",
        "number_token_limit",
        "string_limit",
        "value_bytes_limit",
    }
)


def encode_decimal(value: Decimal) -> dict[str, str]:
    return {DECIMAL_WIRE_KEY: str(value)}


def decode_decimal(value: dict) -> Decimal | dict:
    if value.keys() == {DECIMAL_WIRE_KEY}:
        return Decimal(value[DECIMAL_WIRE_KEY])
    return value


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            fail("duplicate_json_key")
        result[key] = value
    return result


def reject_constant(token: str) -> Never:
    fail("non_finite_number")


def decode_tree(raw: bytes, format: str) -> Any:
    text = raw.decode("utf-8")
    if format == "json":
        value = json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_int=bounded_integer,
            parse_float=bounded_decimal,
            parse_constant=reject_constant,
        )
    else:
        value = tomllib.loads(text, parse_float=Decimal)
    return bounded_value(value, normalize_numbers=True)


def _set_memory_ceiling(limit: int, max_bytes: int) -> None:
    soft, _ = resource.getrlimit(limit)
    ceiling = max_bytes if soft == resource.RLIM_INFINITY else min(soft, max_bytes)
    resource.setrlimit(limit, (ceiling, ceiling))
    if resource.getrlimit(limit) != (ceiling, ceiling):
        raise ValueError("worker_memory_limit_unavailable")


def enforce_worker_memory_limit(max_bytes: int) -> None:
    """Require an address-space ceiling on Linux; try a data ceiling on macOS."""
    try:
        _set_memory_ceiling(resource.RLIMIT_AS, max_bytes)
    except (AttributeError, OSError, ValueError):
        if sys.platform != "darwin":
            raise
        # macOS can refuse either ceiling when the interpreter already maps more.
        try:
            _set_memory_ceiling(resource.RLIMIT_DATA, max_bytes)
        except (AttributeError, OSError, ValueError):
            # The worker's own size and time bounds remain in force.
            pass


def _document_peak_bytes() -> int:
    if sys.platform == "linux":
        try:
            with open("/proc/self/status", "rb") as status:
                for line in status:
                    if line.startswith(b"VmHWM:"):
                        _, peak, unit = line.split()
                        if unit == b"kB":
                            return int(peak) * 1024
                        break
        except (OSError, ValueError):
            # Keep the conservative rusage check when procfs is unavailable.
            pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak * (1 if sys.platform == "darwin" else 1024)


def document_worker() -> None:
    """Decode only in the trusted child, with a fixed-size JSON reply on a regular file."""
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (DOCUMENT_OUTPUT_BYTES, DOCUMENT_OUTPUT_BYTES))
    try:
        enforce_worker_memory_limit(DOCUMENT_MEMORY_BYTES)
    except (AttributeError, OSError, ValueError):
        sys.stdout.write('[false,"document_worker_limit"]')
        return
    try:
        raw = sys.stdin.buffer.read(INDEX_BYTES + 1)
        if len(raw) > INDEX_BYTES:
            fail("document_limit")
        value = decode_tree(raw, sys.argv[2])
        # Linux rusage can carry the spawning process's peak across vfork/exec.
        if _document_peak_bytes() > DOCUMENT_MEMORY_BYTES:
            fail("document_worker_limit")
        reply = [True, value]
    except PluginValidationError as error:
        reply = [False, str(error)]
    except (MemoryError, RecursionError):
        reply = [False, "document_worker_limit"]
    except UnicodeError:
        reply = [False, "invalid_utf8"]
    except (ArithmeticError, ValueError):
        reply = [False, "invalid_document"]
    json.dump(reply, sys.stdout, default=encode_decimal, separators=(",", ":"), allow_nan=False)


def run_document_worker(raw: bytes, format: str, deadline: float) -> list:
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from app.core.plugin_validation import document_worker; document_worker()"
    )
    command = [sys.executable, "-I", "-c", bootstrap, str(Path(__file__).parents[2]), format]
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as result:
        source.write(raw)
        source.seek(0)
        with subprocess.Popen(
            command, stdin=source, stdout=result, stderr=subprocess.DEVNULL
        ) as worker:
            try:
                worker.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.wait()
            if worker.returncode != 0:
                fail("document_worker_failed")
        result.seek(0)
        output = result.read(DOCUMENT_OUTPUT_BYTES + 1)
        if len(output) > DOCUMENT_OUTPUT_BYTES:
            fail("document_worker_limit")
        return json.loads(output, object_hook=decode_decimal)


def decode_document(
    raw: bytes, *, format: str = "json", limit: int = MANIFEST_BYTES, deadline: float | None = None
) -> Any:
    """Read untrusted bytes in a killable worker. Async callers also offload this wrapper."""
    if len(raw) > min(limit, INDEX_BYTES):
        fail("document_limit")
    if format not in {"json", "toml"}:
        fail("unsupported_format")
    end = time.monotonic() + DOCUMENT_SECONDS
    deadline = end if deadline is None else min(deadline, end)
    if time.monotonic() >= deadline:
        fail("document_deadline")
    try:
        ok, value = run_document_worker(raw, format, deadline)
    except subprocess.TimeoutExpired:
        raise PluginValidationError("document_deadline") from None
    except PluginValidationError:
        raise
    except (OSError, ValueError, TypeError, ArithmeticError, RecursionError):
        raise PluginValidationError("document_worker_failed") from None
    if time.monotonic() >= deadline:
        fail("document_deadline")
    if ok is True:
        return value
    if ok is False and isinstance(value, str) and value in DOCUMENT_ERRORS:
        fail(value)
    fail("document_worker_failed")


def matches_type(value: Any, kind: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "integer": type(value) is int or (type(value) is float and value.is_integer()),
        "number": type(value) in (int, float, Decimal),
        "boolean": type(value) is bool,
        "null": value is None,
    }.get(kind, False)


def json_key(value: Any) -> tuple:
    """Hashable schema equality, with exact numbers distinct from booleans."""
    if type(value) is float:
        return ("number", Decimal(str(value)))
    if type(value) in (int, Decimal):
        return ("number", value)
    if isinstance(value, list):
        return ("array", tuple(json_key(item) for item in value))
    if isinstance(value, dict):
        return ("object", frozenset((key, json_key(item)) for key, item in value.items()))
    return (type(value), value)


def json_equal(left: Any, right: Any) -> bool:
    return json_key(left) == json_key(right)


def schema_matches(value: Any, schema: dict, root: dict) -> bool:
    try:
        validate_schema(value, schema, root)
        return True
    except PluginValidationError:
        return False


def validate_schema(value: Any, schema: dict, root: dict | None = None) -> None:
    if not schema:
        return
    root = schema if root is None else root
    supported = {
        "$schema",
        "$id",
        "$defs",
        "$ref",
        "title",
        "description",
        "default",
        "type",
        "const",
        "enum",
        "pattern",
        "format",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "properties",
        "required",
        "additionalProperties",
        "propertyNames",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "contains",
        "allOf",
        "if",
        "then",
        "else",
        "not",
    }
    if schema.keys() - supported:
        fail("unsupported_schema_keyword")
    if "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/$defs/"):
            fail("unsupported_schema_reference")
        validate_schema(value, root["$defs"][reference.removeprefix("#/$defs/")], root)
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(matches_type(value, kind) for kind in kinds):
            fail("schema_type")
    if "const" in schema and not json_equal(value, schema["const"]):
        fail("schema_const")
    if "enum" in schema and not any(json_equal(value, item) for item in schema["enum"]):
        fail("schema_enum")
    scalar_constraints(value, schema)
    container_constraints(value, schema, root)
    for child in schema.get("allOf", []):
        validate_schema(value, child, root)
    if "not" in schema and schema_matches(value, schema["not"], root):
        fail("schema_not")
    if "if" in schema:
        branch = "then" if schema_matches(value, schema["if"], root) else "else"
        validate_schema(value, schema.get(branch, {}), root)


def scalar_constraints(value: Any, schema: dict) -> None:
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf):
            fail("schema_string_length")
        if "pattern" in schema:
            pattern = schema["pattern"]
            # The released identifier patterns are whole-string constraints.
            if pattern.startswith("^") and pattern.endswith("$"):
                pattern = pattern[:-1] + r"\Z"
            if re.search(pattern, value) is None:
                fail("schema_pattern")
        if schema.get("format") == "date-time":
            utc_timestamp(value)
    elif type(value) in (int, float, Decimal):
        if type(value) is float and not math.isfinite(value):
            fail("non_finite_number")
        if type(value) is Decimal and not value.is_finite():
            fail("non_finite_number")
        minimum, maximum = schema.get("minimum", -math.inf), schema.get("maximum", math.inf)
        if (
            not decimal_comparable(minimum)
            <= decimal_comparable(value)
            <= decimal_comparable(maximum)
        ):
            fail("schema_numeric_bounds")


def decimal_comparable(value: int | float | Decimal) -> int | Decimal:
    return Decimal(str(value)) if isinstance(value, float) else value


def container_constraints(value: Any, schema: dict, root: dict) -> None:
    if isinstance(value, dict):
        if set(schema.get("required", [])) - value.keys():
            fail("schema_required")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if "propertyNames" in schema:
                validate_schema(key, schema["propertyNames"], root)
            child = properties.get(key, schema.get("additionalProperties", {}))
            if child is False:
                fail("schema_unknown_field")
            validate_schema(item, child, root)
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf):
            fail("schema_array_length")
        if schema.get("uniqueItems") and len({json_key(item) for item in value}) != len(value):
            fail("schema_duplicate_item")
        for item in value:
            validate_schema(item, schema.get("items", {}), root)
        if "contains" in schema and not any(
            schema_matches(item, schema["contains"], root) for item in value
        ):
            fail("schema_contains")
