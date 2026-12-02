"""Validate worker outcomes before returning them to the existing consumers."""

from collections.abc import Sequence
from typing import Any, cast, get_args

from app.api.plugin_extension_http import ExtensionError, InvalidRouteResult
from app.cli.plugin_development import PluginCommandError
from app.core import plugin_sdk as sdk
from app.core.plugin_callback_readers import reader_in
from app.core.plugin_callback_values import count, http_result_in, metric_in, public_json
from app.core.plugin_dispatch_errors import CallbackFailed
from app.core.plugin_health_contract import HealthErrorCode
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_metric_contract import HistoryErrorCode
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_schema import IMPORT_INGRESS_STATUSES, PARSER_ERROR_CODES, SEND_ERROR_CODES
from app.core.plugin_sdk_values import limit_daily_reads
from app.core.plugin_types import (
    CandidateKey,
    DailyReaderMetric,
    DeviceCandidate,
    DeviceMerge,
    LegacySourceBinding,
    SourceCandidate,
    SourceSelection,
)
from app.core.plugin_wire import CallbackErrorFamily, ReplyCode
from app.core.plugin_wire_values import WireError
from app.services.archive.plugin_payloads import PluginArchiveError
from app.services.dashboard_views.plugin_devices import merge_device_views
from app.services.interpretation.plugin_metrics import PluginMetricError
from app.services.operations.plugin_export import DispatchExportError, ExportError
from app.services.providers.plugin_import_limits import ImportParseError
from app.services.providers.plugin_ingress import summary
from app.services.readers.plugin_reading import candidate_key, checked_holders, flatten_holders
from app.services.synchronization.plugin_runtime import PluginRuntimeError

_HEALTH = frozenset(get_args(HealthErrorCode))
_HISTORY = frozenset(get_args(HistoryErrorCode))


def _family_error(interface: str, code: ReplyCode, family: CallbackErrorFamily) -> Exception:
    if family is CallbackErrorFamily.HEALTH and code.value in _HEALTH:
        return sdk.HealthReadError(cast(HealthErrorCode, code.value))
    if family is CallbackErrorFamily.HISTORY and code.value in _HISTORY:
        return sdk.MetricHistoryError(cast(HistoryErrorCode, code.value))
    if (
        family is CallbackErrorFamily.SEND
        and interface == "senders"
        and code.value in SEND_ERROR_CODES
    ):
        return SendError(code.value)
    if family is CallbackErrorFamily.INGRESS and interface == "imports":
        if (status := IMPORT_INGRESS_STATUSES.get(code.value)) is not None:
            return IngressError(status, code.value)
    if family is CallbackErrorFamily.HTTP:
        return PluginHttpError(code.value)
    return CallbackFailed(ReplyCode.CALLBACK_FAILED)


def callback_error(
    interface: str,
    code: ReplyCode,
    *,
    family: CallbackErrorFamily | None = None,
) -> Exception:
    if family is not None:
        return _family_error(interface, code, family)
    if interface == "routes" and code is ReplyCode.INVALID_ROUTE_RESULT:
        return InvalidRouteResult()
    if interface == "routes" and code is ReplyCode.ROUTE_FAILED:
        return ExtensionError(500, code.value)
    if interface == "routes" and code in (ReplyCode.INVALID_DOWNLOAD, ReplyCode.EXPORT_LIMIT):
        return DispatchExportError(code.value)
    if code.value.startswith("sql_") or code in (
        ReplyCode.INVALID_PLUGIN_STATEMENT,
        ReplyCode.TRANSACTION_CLOSED,
        ReplyCode.TRANSACTION_READONLY,
        ReplyCode.TRANSACTION_TIMEOUT,
    ):
        return sdk.SqlError(code.value)
    if code in (ReplyCode.RUNTIME_CAPACITY, ReplyCode.RECURSIVE_CALL, ReplyCode.PLUGIN_UNAVAILABLE):
        return PluginRuntimeError(code.value)
    if code in (ReplyCode.INVALID_DELIVERY, ReplyCode.INVALID_IMPORT_SUMMARY):
        return IngressError(400, code.value)
    if interface == "imports" and code is ReplyCode.INVALID_PROGRESS:
        return IngressError(400, code.value)
    if interface == "normalizers" and code is ReplyCode.INVALID_REPLAY_RESULT:
        return PluginCommandError(code.value, 1)
    if code is ReplyCode.IMPORT_LIMIT_EXCEEDED:
        return sdk.ImportLimitExceeded(code.value)
    if interface == "imports" and code.value in PARSER_ERROR_CODES:
        return ImportParseError(code.value)
    if code.value.startswith(("archive_", "projection_")):
        return PluginArchiveError(code.value)
    if code in (
        ReplyCode.INVALID_METRIC_RESULT,
        ReplyCode.METRIC_INPUT_BUDGET,
        ReplyCode.METRIC_OUTPUT_BUDGET,
        ReplyCode.METRIC_WINDOW,
    ):
        return PluginMetricError(code.value)
    if interface == "exporters":
        return DispatchExportError(code.value)
    if code in (ReplyCode.SDK_UNAVAILABLE, ReplyCode.TRANSACTION_BUSY, ReplyCode.TRANSACTION_IDLE):
        return SdkError(code.value)
    return CallbackFailed(code)


def result_in(interface: str, slot: str, value: Any) -> Any:
    match interface:
        case "readers":
            return reader_in(slot, value)
        case "normalizers":
            return count(value)
        case "imports" | "webhooks":
            return summary(value)
        case "metrics":
            return metric_in(value)
        case "routes" if isinstance(value, sdk.Download):
            return value
        case "exporters":
            if not isinstance(value, sdk.Download):
                raise ExportError("invalid_download")
            return value
        case "jobs" | "events" | "senders":
            if value is not None:
                raise WireError()
            return None
        case "routes":
            return http_result_in(value)
        case "umay" | "sources":
            return public_json(value)
        case _:
            raise WireError()


def _owned(binding: LegacySourceBinding, keys: Sequence[CandidateKey]) -> bool:
    return any(
        (key.source, key.provider) == (binding.source_code, binding.provider) for key in keys
    )


def workout_policy_result(
    result: SourceSelection,
    candidates: Sequence[SourceCandidate],
    binding: LegacySourceBinding,
) -> SourceSelection:
    keys = {candidate_key(item) for item in candidates}
    if len(keys) != len(candidates):
        raise ValueError("duplicate_workout_identity")
    parents = checked_holders(result, keys)
    flatten_holders(parents)
    if any(not _owned(binding, (child, parent)) for child, parent in result.holders):
        raise ValueError("unrelated_workout_selection")
    return result


def device_policy_result(
    result: Sequence[DeviceMerge],
    candidates: Sequence[DeviceCandidate],
    binding: LegacySourceBinding,
) -> Sequence[DeviceMerge]:
    for group in result:
        if len(group.members) > 1 and not _owned(binding, group.members):
            raise ValueError("unrelated_device_group")
    merge_device_views(candidates, (lambda _: result,))
    return result


def _reader_identities(slot: str, result: Any, provider: str):
    match slot:
        case "daily":
            for read in result:
                for fields in read.days.values():
                    yield from ((item.source, item.provider) for item in fields.values())
        case "heart_rate":
            yield from ((source, provider) for _, _, source in result.samples)
            yield from (
                (source, provider)
                for source in (result.activity_source, result.summary_source)
                if source is not None
            )
        case "workouts":
            yield from ((row["source_code"], row["provider"]) for row in result)
        case "devices":
            yield from ((item.identity.source, item.identity.provider) for item in result)
        case "availability":
            if result.available != (result.reason is None):
                raise ValueError("invalid_reader_availability")
            yield result.source, result.provider


def reader_result(
    slot: str,
    result: Any,
    binding: LegacySourceBinding,
    *,
    daily_metrics: tuple[DailyReaderMetric, ...] | None,
) -> Any:
    if slot == "daily" and daily_metrics is not None:
        result = limit_daily_reads(result, daily_metrics)
    expected = binding.source_code, binding.provider
    if any(row != expected for row in _reader_identities(slot, result, binding.provider)):
        raise ValueError("reader_identity_mismatch")
    return result
