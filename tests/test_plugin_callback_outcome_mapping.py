"""Worker callback outcomes: reply codes become domain errors, results are validated per slot."""

from datetime import UTC, date, datetime

import pytest

from app.api.plugin_extension_http import ExtensionError, InvalidRouteResult
from app.cli.plugin_development import PluginCommandError
from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_errors import CallbackFailed
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_types import (
    CandidateKey,
    DailyRead,
    DailyValue,
    DeviceCandidate,
    DeviceMerge,
    HeartRead,
    LegacySourceBinding,
    MetricResult,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
)
from app.core.plugin_wire import CallbackErrorFamily, ReplyCode
from app.core.plugin_wire_values import WireError
from app.plugin_dispatch_results import (
    callback_error,
    device_policy_result,
    reader_result,
    result_in,
    workout_policy_result,
)
from app.services.archive.plugin_payloads import PluginArchiveError
from app.services.interpretation.plugin_metrics import PluginMetricError
from app.services.operations.plugin_export import DispatchExportError, ExportError
from app.services.providers.plugin_import_limits import ImportParseError
from app.services.synchronization.plugin_runtime import PluginRuntimeError

R = ReplyCode
F = CallbackErrorFamily


@pytest.mark.parametrize(
    ("interface", "code", "family", "expected"),
    [
        ("readers", R.INVALID_WINDOW, F.HEALTH, sdk.HealthReadError),
        ("metrics", R.INVALID_CURSOR, F.HISTORY, sdk.MetricHistoryError),
        ("senders", R.DELIVERY_CONFLICT, F.SEND, SendError),
        ("imports", R.IMPORT_CANCELLED, F.INGRESS, IngressError),
        ("jobs", R.FORBIDDEN_URL, F.HTTP, PluginHttpError),
        # the family only applies where it is defined for that code and interface
        ("readers", R.ROUTE_FAILED, F.HEALTH, CallbackFailed),
        ("readers", R.ROUTE_FAILED, F.HISTORY, CallbackFailed),
        ("jobs", R.DELIVERY_CONFLICT, F.SEND, CallbackFailed),
        ("senders", R.ROUTE_FAILED, F.SEND, CallbackFailed),
        ("jobs", R.IMPORT_CANCELLED, F.INGRESS, CallbackFailed),
        ("imports", R.ROUTE_FAILED, F.INGRESS, CallbackFailed),
        ("routes", R.INVALID_ROUTE_RESULT, None, InvalidRouteResult),
        ("routes", R.ROUTE_FAILED, None, ExtensionError),
        ("routes", R.INVALID_DOWNLOAD, None, DispatchExportError),
        ("routes", R.EXPORT_LIMIT, None, DispatchExportError),
        ("jobs", R.SQL_RESULT_BUDGET, None, sdk.SqlError),
        ("jobs", R.INVALID_PLUGIN_STATEMENT, None, sdk.SqlError),
        ("jobs", R.TRANSACTION_CLOSED, None, sdk.SqlError),
        ("jobs", R.TRANSACTION_READONLY, None, sdk.SqlError),
        ("jobs", R.TRANSACTION_TIMEOUT, None, sdk.SqlError),
        ("jobs", R.RUNTIME_CAPACITY, None, PluginRuntimeError),
        ("jobs", R.RECURSIVE_CALL, None, PluginRuntimeError),
        ("jobs", R.PLUGIN_UNAVAILABLE, None, PluginRuntimeError),
        ("jobs", R.INVALID_DELIVERY, None, IngressError),
        ("jobs", R.INVALID_IMPORT_SUMMARY, None, IngressError),
        ("imports", R.INVALID_PROGRESS, None, IngressError),
        ("normalizers", R.INVALID_REPLAY_RESULT, None, PluginCommandError),
        ("jobs", R.IMPORT_LIMIT_EXCEEDED, None, sdk.ImportLimitExceeded),
        ("imports", R.INVALID_XML, None, ImportParseError),
        ("imports", R.XML_STRUCTURE_LIMIT, None, ImportParseError),
        ("jobs", R.ARCHIVE_BATCH_LIMIT, None, PluginArchiveError),
        ("jobs", R.PROJECTION_INVALID, None, PluginArchiveError),
        ("metrics", R.INVALID_METRIC_RESULT, None, PluginMetricError),
        ("metrics", R.METRIC_INPUT_BUDGET, None, PluginMetricError),
        ("metrics", R.METRIC_OUTPUT_BUDGET, None, PluginMetricError),
        ("metrics", R.METRIC_WINDOW, None, PluginMetricError),
        ("exporters", R.EXPORT_FAILED, None, DispatchExportError),
        ("jobs", R.SDK_UNAVAILABLE, None, SdkError),
        ("jobs", R.TRANSACTION_BUSY, None, SdkError),
        ("jobs", R.TRANSACTION_IDLE, None, SdkError),
        ("jobs", R.STOP_FAILED, None, CallbackFailed),
    ],
)
def test_callback_error_maps_codes_to_domain_errors(interface, code, family, expected):
    error = callback_error(interface, code, family=family)
    assert type(error) is expected or isinstance(error, expected)
    if expected is CallbackFailed:
        assert error.code is (R.CALLBACK_FAILED if family else code)


def test_callback_error_keeps_the_code_text_and_ingress_status():
    assert str(callback_error("jobs", R.RUNTIME_CAPACITY)) == "runtime_capacity"
    ingress = callback_error("imports", R.IMPORT_STALLED, family=F.INGRESS)
    assert (ingress.status_code, str(ingress)) == (408, "import_stalled")
    route = callback_error("routes", R.ROUTE_FAILED)
    assert route.status_code == 500


def test_parser_codes_are_import_only():
    assert isinstance(callback_error("imports", R.INVALID_GZIP), ImportParseError)
    assert isinstance(callback_error("jobs", R.INVALID_GZIP), CallbackFailed)


# ---- result_in ------------------------------------------------------------------------------

GOOD_SUMMARY = {"status": "partial", "records": 1, "new": 1, "rows": 1, "skipped": 0, "invalid": 0}


def test_result_in_validates_each_interface_shape():
    assert result_in("normalizers", "x", 4) == 4
    assert result_in("imports", "x", GOOD_SUMMARY) == GOOD_SUMMARY
    assert result_in("webhooks", "x", GOOD_SUMMARY) == GOOD_SUMMARY
    for interface in ("jobs", "events", "senders"):
        assert result_in(interface, "x", None) is None
    assert result_in("umay", "x", {"a": [1]}) == {"a": [1]}
    assert result_in("sources", "x", [1]) == [1]
    assert result_in("routes", "x", {"a": 1}) == {"a": 1}
    download = sdk.Download(b"x", "text/plain", "a.txt")
    assert result_in("routes", "x", download) is download
    assert result_in("exporters", "x", download) is download


@pytest.mark.parametrize(
    ("interface", "value", "error"),
    [
        ("normalizers", -1, WireError),
        ("normalizers", True, WireError),
        ("imports", {"status": "x"}, IngressError),
        ("jobs", 1, WireError),
        ("events", {}, WireError),
        ("senders", "x", WireError),
        ("exporters", b"raw", ExportError),
        ("exporters", None, ExportError),
        ("mystery", None, WireError),
        ("umay", {"a": (1, 2)}, Exception),
    ],
)
def test_result_in_rejections(interface, value, error):
    with pytest.raises(error):
        result_in(interface, "slot", value)


def test_result_in_decodes_metric_and_reader_payloads():
    metric = MetricResult(1.5, "bpm", "m1", ("e1",))
    from app.core.plugin_callback_values import metric_out

    assert result_in("metrics", "x", metric_out(metric)) == metric
    assert result_in(
        "readers", "archive_bounds", {"earliest": "2026-01-01", "latest": None}
    ).earliest == (date(2026, 1, 1))


# ---- policy and reader result checks --------------------------------------------------------

BINDING = LegacySourceBinding("acme.sample", "prov", "pfx", "src")
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def cand(n: int, source="src", provider="prov") -> SourceCandidate:
    return SourceCandidate(f"id{n}", provider, source, {}, T0, T0)


def key(n: int, source="src", provider="prov") -> CandidateKey:
    return CandidateKey(source, provider, f"id{n}")


def test_workout_policy_accepts_a_consistent_selection():
    result = SourceSelection((key(1),), (key(2),), ((key(2), key(1)),))
    assert workout_policy_result(result, [cand(1), cand(2)], BINDING) is result


@pytest.mark.parametrize(
    ("result", "candidates", "message"),
    [
        (SourceSelection((key(1),)), [cand(1), cand(1)], "duplicate_workout_identity"),
        (SourceSelection((key(1),)), [cand(1), cand(2)], "invalid_source_selection"),
        (
            SourceSelection((key(1), key(2)), (), ((key(1), key(2)),)),
            [cand(1), cand(2)],
            "invalid_source_selection",
        ),
        (
            SourceSelection((key(1),), (key(2), key(3)), ((key(2), key(3)), (key(3), key(2)))),
            [cand(1), cand(2), cand(3)],
            "cyclic_source_selection",
        ),
        (
            SourceSelection(
                (key(1, "other", "x"),),
                (key(2, "other", "x"),),
                ((key(2, "other", "x"), key(1, "other", "x")),),
            ),
            [cand(1, "other", "x"), cand(2, "other", "x")],
            "unrelated_workout_selection",
        ),
    ],
)
def test_workout_policy_rejections(result, candidates, message):
    with pytest.raises(ValueError, match=message):
        workout_policy_result(result, candidates, BINDING)


def device(n: int, source="src", provider="prov") -> DeviceCandidate:
    return DeviceCandidate(key(n, source, provider), f"Device {n}")


def test_device_policy_accepts_owned_groups_and_rejects_foreign_ones():
    group = DeviceMerge(key(1), (key(1), key(2)), ("prov",), None)
    assert device_policy_result([group], [device(1), device(2)], BINDING) == [group]
    foreign = DeviceMerge(key(1, "o", "x"), (key(1, "o", "x"), key(2, "o", "x")), ("x",), None)
    with pytest.raises(ValueError, match="unrelated_device_group"):
        device_policy_result([foreign], [device(1, "o", "x"), device(2, "o", "x")], BINDING)
    single = DeviceMerge(key(1, "o", "x"), (key(1, "o", "x"),), ("x",), None)
    device_policy_result([single], [device(1, "o", "x")], BINDING)


def test_device_policy_rejects_unknown_members():
    group = DeviceMerge(key(9), (key(9),), ("prov",), None)
    with pytest.raises(ValueError):
        device_policy_result([group], [device(1)], BINDING)


def daily(source="src", provider="prov", **extra) -> DailyRead:
    return DailyRead({date(2026, 1, 1): {"steps": DailyValue(1, source, provider), **extra}}, [1.0])


def test_reader_result_accepts_matching_identities_for_every_slot():
    assert reader_result("daily", [daily()], BINDING, daily_metrics=None)
    heart = HeartRead([(T0, 60, "src")], "src", False, [], "src")
    assert reader_result("heart_rate", heart, BINDING, daily_metrics=None) is heart
    workouts = [{"source_code": "src", "provider": "prov"}]
    assert reader_result("workouts", workouts, BINDING, daily_metrics=None) is workouts
    devices = [device(1)]
    assert reader_result("devices", devices, BINDING, daily_metrics=None) is devices
    bounds = SourceAvailability("src", "prov", True, None, None)  # type: ignore[arg-type]
    assert reader_result("availability", bounds, BINDING, daily_metrics=None) is bounds
    assert reader_result("archive_bounds", object(), BINDING, daily_metrics=None)


@pytest.mark.parametrize(
    ("slot", "result"),
    [
        ("daily", [daily(source="other")]),
        ("daily", [daily(provider="other")]),
        ("heart_rate", HeartRead([(T0, 60, "other")], None, False, [], None)),
        ("heart_rate", HeartRead([], "other", False, [], None)),
        ("heart_rate", HeartRead([], None, False, [], "other")),
        ("workouts", [{"source_code": "src", "provider": "other"}]),
        ("devices", [device(1, "other")]),
        ("availability", SourceAvailability("other", "prov", True, None, None)),  # type: ignore[arg-type]
    ],
)
def test_reader_result_rejects_foreign_identities(slot, result):
    with pytest.raises(ValueError, match="reader_identity_mismatch"):
        reader_result(slot, result, BINDING, daily_metrics=None)


def test_reader_result_rejects_inconsistent_availability():
    for available, reason in ((True, "empty"), (False, None)):
        value = SourceAvailability("src", "prov", available, None, reason)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="invalid_reader_availability"):
            reader_result("availability", value, BINDING, daily_metrics=None)


def test_reader_result_limits_daily_metrics_before_checking_identities():
    row = DailyRead(
        {
            date(2026, 1, 1): {
                "steps": DailyValue(1, "src", "prov"),
                "spo2": DailyValue(97, "foreign", "other"),
            }
        },
        [1.0],
    )
    limited = reader_result("daily", [row], BINDING, daily_metrics=("steps",))
    assert set(limited[0].days[date(2026, 1, 1)]) == {"steps"}
    assert limited[0].step_hours == [1.0]
    with pytest.raises(ValueError, match="reader_identity_mismatch"):
        reader_result("daily", [row], BINDING, daily_metrics=None)
