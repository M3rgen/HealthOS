"""Executable public SDK examples and persistence identity/effect contracts."""

import ast
import dataclasses
import inspect
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import inf, nextafter
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast, get_args, get_type_hints
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.core import plugin_sdk as sdk
from app.core.plugin_types import ActorId, ManifestDigest, Slot, SnapshotDigest
from app.core.plugin_validation import PluginValidationError

ROOT = Path(__file__).resolve().parents[1]


class Recorder:
    def __init__(self, protocol):
        self.protocol = protocol
        self.calls = []

    def __getattr__(self, name):
        signature = inspect.signature(getattr(self.protocol, name))

        def record(*args, **kwargs):
            signature.bind(None, *args, **kwargs)
            self.calls.append((name, args, kwargs))

        return record


@pytest.fixture
def documented_registrations():
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text()
    fields = get_type_hints(sdk.PluginContext)
    ctx = SimpleNamespace(
        **{
            name: Recorder(protocol)
            for name, protocol in fields.items()
            if name
            in {
                "routes",
                "sources",
                "normalizers",
                "readers",
                "jobs",
                "events",
                "imports",
                "webhooks",
                "exporters",
                "senders",
                "metrics",
                "umay",
            }
        }
    )
    count = 0
    for text in re.findall(r"```python\n(.*?)```", standard, re.S):
        if "def setup(ctx)" not in text:
            continue
        namespace = {}
        exec(compile(ast.parse(text), "<public-example>", "exec"), namespace)
        namespace["setup"](ctx)
        count += 1
    assert count >= 6
    return ctx


def test_every_documented_python_setup_registers_against_public_signatures(
    documented_registrations,
):
    ctx = documented_registrations
    assert all(
        getattr(ctx, name).calls
        for name in (
            "routes",
            "sources",
            "readers",
            "jobs",
            "events",
            "imports",
            "webhooks",
            "exporters",
            "senders",
            "metrics",
            "umay",
        )
    )


async def test_documented_source_and_reader_register_together_and_read_the_archive(
    documented_registrations,
):
    ctx = documented_registrations
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())
    manifest.pop("frontend")
    manifest["extensions"] = ["sources"]
    registrations = [
        sdk.Registration(
            "sources",
            args[0],
            options[callback_name],
            effect="write",
            source_code=options.get("source_code"),
        )
        for recorder, callback_name in ((ctx.sources, "pull"), (ctx.readers, "daily"))
        for _, args, options in recorder.calls
    ]
    sdk.validate_registrations(manifest, registrations)
    archive = AsyncMock(spec=sdk.Archive)
    archive.append_payload.return_value = sdk.PayloadReceipt("payload", "digest", 13)
    archive.daily.return_value = [sdk.DailyRead({})]
    call = SimpleNamespace(archive=archive)
    await registrations[0].callback(call)
    archive.append_payload.assert_awaited_once_with(b'{"steps":123}', media_type="application/json")
    records = archive.append_records.call_args.args[0]
    assert records[0]["payload_id"] == "payload"
    assert records[0]["body"] == {"steps": 123}
    window = sdk.ReadWindow(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
    assert await registrations[1].callback(call, window) == [sdk.DailyRead({})]
    archive.daily.assert_awaited_once_with("steps", window=window)


@pytest.mark.parametrize("kind", ["imports", "webhooks"])
async def test_documented_ingress_callbacks_archive_input_and_return_import_summary(
    documented_registrations,
    kind,
):
    recorder = getattr(documented_registrations, kind)
    callback = recorder.calls[0][1][1]
    archive = AsyncMock(spec=sdk.Archive)
    receipt = sdk.PayloadReceipt("payload", "digest", 2)
    archive.append_stream.return_value = archive.append_payload.return_value = receipt
    call = SimpleNamespace(archive=archive)
    if kind == "imports":

        async def chunks():
            yield b"{}"

        stream, operation = chunks(), SimpleNamespace(id="operation")
        result = await callback(call, stream, operation)
        archive.append_stream.assert_awaited_once_with(stream, operation=operation)
    else:
        result = await callback(call, b"{}")
        archive.append_payload.assert_awaited_once_with(b"{}", media_type="application/json")
    assert set(result) == sdk.ImportSummary.__required_keys__
    assert result["status"] == "complete"
    assert all(type(result[key]) is int and result[key] == 0 for key in result if key != "status")


def test_readers_value_shapes_match_existing_public_read_shapes():
    from app.services.readers import reading

    for name in ("DailyValue", "DailyRead", "HeartRead", "ArchiveBounds", "ArchiveReaders"):
        fields = [field.name for field in dataclasses.fields(getattr(reading, name))]
        if name == "DailyValue":
            fields.append("definition")
        assert [field.name for field in dataclasses.fields(getattr(sdk, name))] == fields
    definition = dataclasses.fields(sdk.DailyValue)[-1]
    assert definition.default is None
    assert (
        definition.type
        == Literal["RMSSD", "SDNN", "daily_average", "mean_distinct_timestamps"] | None
    )
    assert sdk.WorkoutRecord.__required_keys__ == reading.WorkoutRecord.__required_keys__
    assert sdk.WorkoutRecord.__optional_keys__ == reading.WorkoutRecord.__optional_keys__


def test_setup_secret_interface_cannot_read_and_transaction_cannot_commit():
    assert not hasattr(sdk.SecretDescriptors, "read")
    assert hasattr(sdk.Secrets, "read")
    assert not hasattr(sdk.Transaction, "commit")
    assert not hasattr(sdk.Transaction, "rollback")
    assert inspect.iscoroutinefunction(sdk.Lifecycle.start)
    assert inspect.iscoroutinefunction(sdk.ManagedWork.run)


@pytest.mark.parametrize("kind", ["senders", "exporters", "imports", "webhooks", "sources", "jobs"])
def test_effects_with_external_or_persistent_consequences_are_write(kind):
    assert sdk.registration_effect(kind) == "write"


def test_route_and_tool_effects():
    assert sdk.registration_effect("routes", method="GET") == "read"
    assert sdk.registration_effect("routes", method="POST") == "write"
    assert sdk.registration_effect("umay_tools", effect="write") == "write"
    assert inspect.signature(sdk.UmayTools.add).parameters["effect"].default == "read"


def test_candidate_identity_binds_every_consent_coordinate():
    identity = sdk.CandidateIdentity(
        ActorId("actor"),
        "session-hash",
        sdk.RegistryIdentity("origin"),
        2,
        SnapshotDigest("snapshot"),
        sdk.PluginId("example.daily"),
        "0.1.0",
        "1" * 40,
        sdk.ArchiveDigest("2" * 64),
        ManifestDigest("3" * 64),
    )
    candidate = sdk.Candidate(
        sdk.CandidateHandle("opaque"), identity, datetime.now(UTC) + timedelta(seconds=120)
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        candidate.identity = identity  # pyright: ignore[reportAttributeAccessIssue]
    for field in dataclasses.fields(identity):
        value = getattr(identity, field.name)
        changed = dataclasses.replace(
            identity, **{field.name: value + 1 if isinstance(value, int) else value + "x"}
        )
        assert identity != changed


async def callback(call):
    return {"enabled": True}


def test_candidate_registration_declared_kinds_completeness_and_collision():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())
    registration = sdk.Registration("routes", "status", callback, method="GET")
    sdk.validate_registrations(manifest, [registration])
    for registrations in (
        [],
        [registration, registration],
        [sdk.Registration("jobs", "refresh", callback)],
    ):
        with pytest.raises(PluginValidationError):
            sdk.validate_registrations(manifest, registrations)


@pytest.mark.parametrize(
    "method, effect",
    [
        ("GET", "read"),
        ("HEAD", "read"),
        ("POST", "write"),
        ("PUT", "write"),
        ("PATCH", "write"),
        ("DELETE", "write"),
    ],
)
def test_route_admission_classifies_the_registered_method(method, effect):
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())
    registration = sdk.Registration("routes", "status", callback, effect=effect, method=method)
    sdk.validate_registrations(manifest, [registration])
    incorrect = dataclasses.replace(registration, effect="write" if effect == "read" else "read")
    with pytest.raises(PluginValidationError, match="^invalid_effect$"):
        sdk.validate_registrations(manifest, [incorrect])


@pytest.mark.parametrize("method", [None, "post", "TRACE"])
def test_route_admission_requires_a_supported_method(method):
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())
    registration = sdk.Registration("routes", "status", callback, method=method)
    with pytest.raises(PluginValidationError, match="^invalid_route_method$"):
        sdk.validate_registrations(manifest, [registration])


def test_sender_admission_requires_every_registered_host_to_be_declared(documented_registrations):
    ((_, (local_id, send), options),) = documented_registrations.senders.calls
    hosts = tuple(options["hosts"])
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())
    manifest["extensions"] = ["senders"]
    manifest["permissions"]["outbound_hosts"] = [*hosts, "other.example.org"]
    registration = sdk.Registration("senders", local_id, send, effect="write", hosts=hosts)
    sdk.validate_registrations(manifest, [registration])

    for missing in (None, ()):
        with pytest.raises(PluginValidationError, match="^missing_sender_hosts$"):
            sdk.validate_registrations(manifest, [dataclasses.replace(registration, hosts=missing)])
    for host in ("undeclared.example.org", f"sub.{hosts[0]}"):
        changed = dataclasses.replace(registration, hosts=(*hosts, host))
        with pytest.raises(PluginValidationError, match="^undeclared_sender_host$"):
            sdk.validate_registrations(manifest, [changed])


@pytest.mark.parametrize("kind", ["senders", "exporters", "imports", "webhooks", "sources", "jobs"])
def test_candidate_rejects_read_effect_for_mandatory_write_kinds(receiver_manifest, kind):
    receiver_manifest["extensions"] = [kind]
    if kind == "webhooks":
        allowed = webhook_registration(max_body_bytes=33554432)
    else:
        receiver_manifest.pop("public_receivers")
        hosts = ("api.example.org",) if kind == "senders" else None
        if hosts:
            receiver_manifest["permissions"]["outbound_hosts"] = list(hosts)
        allowed = sdk.Registration(kind, "daily", callback, effect="write", hosts=hosts)
    with pytest.raises(PluginValidationError, match="^invalid_effect$"):
        sdk.validate_registrations(receiver_manifest, [dataclasses.replace(allowed, effect="read")])
    sdk.validate_registrations(receiver_manifest, [allowed])


def test_budgets_are_frozen_and_keep_specialized_limits_separate():
    budgets = sdk.DEFAULT_BUDGETS
    assert (budgets.startup_seconds, budgets.shutdown_seconds, budgets.callback_seconds) == (
        30,
        10,
        30,
    )
    assert budgets.code_compressed_bytes > budgets.http_response_bytes > budgets.metadata_bytes
    assert budgets.metric_records == 50_000
    with pytest.raises(dataclasses.FrozenInstanceError):
        budgets.callback_seconds = 0  # pyright: ignore[reportAttributeAccessIssue]


@pytest.fixture
def receiver_manifest():
    return json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())


def webhook_registration(**kwargs):
    return sdk.Registration(
        "webhooks",
        "ingest",
        callback,
        effect="write",
        webhook=sdk.WebhookRegistration("receiver_token", **kwargs),
    )


def test_public_receiver_setup_matches_all_descriptor_defaults(receiver_manifest):
    registration = webhook_registration(max_body_bytes=33554432)
    sdk.validate_registrations(receiver_manifest, [registration])
    assert inspect.signature(sdk.Webhooks.add).parameters["requests_per_minute"].default == 30
    # No public receivers still permits the original private webhook contract.
    receiver_manifest.pop("public_receivers")
    sdk.validate_registrations(receiver_manifest, [webhook_registration()])


def test_webhook_uniqueness_uses_local_ids_for_public_and_private_handlers(receiver_manifest):
    from app.core.plugin_paths import tool_name

    public_id = tool_name(receiver_manifest["id"], "daily")
    receiver_manifest["public_receivers"][0]["handler"] = public_id
    receiver_manifest["secrets"].append(
        {**receiver_manifest["secrets"][0], "name": "private_token"}
    )
    public = dataclasses.replace(webhook_registration(max_body_bytes=33554432), local_id=public_id)
    private = sdk.Registration(
        "webhooks",
        "daily",
        callback,
        effect="write",
        webhook=sdk.WebhookRegistration("private_token"),
    )
    sdk.validate_registrations(receiver_manifest, [public, private])
    for repeated in (public, private):
        with pytest.raises(PluginValidationError, match="registration_collision"):
            sdk.validate_registrations(receiver_manifest, [public, private, repeated])


@pytest.mark.parametrize(
    "registration",
    [
        sdk.Registration("webhooks", "ingest", callback, effect="write"),
        sdk.Registration(
            "webhooks",
            "other",
            callback,
            effect="write",
            webhook=sdk.WebhookRegistration("receiver_token", 33554432),
        ),
        webhook_registration(),
        webhook_registration(max_body_bytes=33554432, requests_per_minute=31),
        sdk.Registration(
            "webhooks",
            "ingest",
            callback,
            effect="write",
            webhook=sdk.WebhookRegistration("undeclared", 33554432),
        ),
        sdk.Registration(
            "routes", "ingest", callback, webhook=sdk.WebhookRegistration("receiver_token")
        ),
    ],
)
def test_public_receiver_setup_mismatch_fails_closed(receiver_manifest, registration):
    with pytest.raises(PluginValidationError):
        sdk.validate_registrations(receiver_manifest, [registration])


def test_public_secret_is_exclusive_even_for_a_local_handler(receiver_manifest):
    with pytest.raises(PluginValidationError, match="secret_reused"):
        sdk.validate_registrations(
            receiver_manifest,
            [
                webhook_registration(max_body_bytes=33554432),
                sdk.Registration(
                    "webhooks",
                    "local",
                    callback,
                    effect="write",
                    webhook=sdk.WebhookRegistration("receiver_token"),
                ),
            ],
        )


@pytest.mark.parametrize("rate", [0, 1001, True, 1.5])
def test_local_webhook_rate_also_has_strict_integer_bounds(receiver_manifest, rate):
    receiver_manifest.pop("public_receivers")
    with pytest.raises(PluginValidationError, match="rate"):
        sdk.validate_registrations(
            receiver_manifest, [webhook_registration(requests_per_minute=rate)]
        )


@pytest.mark.parametrize("rate,body", [(1, 1), (1000, 268435456)])
def test_local_webhook_limit_boundaries(receiver_manifest, rate, body):
    receiver_manifest.pop("public_receivers")
    sdk.validate_registrations(
        receiver_manifest, [webhook_registration(requests_per_minute=rate, max_body_bytes=body)]
    )


@pytest.mark.parametrize("handler", ["private_hook", "private--hook", "a" * 48])
def test_private_webhook_rejects_invalid_or_overlong_qualified_names(receiver_manifest, handler):
    receiver_manifest.pop("public_receivers")
    registration = dataclasses.replace(webhook_registration(), local_id=handler)
    with pytest.raises(PluginValidationError, match="invalid_local_id|tool_name_limit"):
        sdk.validate_registrations(receiver_manifest, [registration])


def test_private_webhook_accepts_the_qualified_name_length_boundary(receiver_manifest):
    from app.core.plugin_paths import sql_prefix, tool_name

    receiver_manifest.pop("public_receivers")
    handler = "a" * (64 - len(sql_prefix(receiver_manifest["id"])))
    assert len(tool_name(receiver_manifest["id"], handler)) == 64
    sdk.validate_registrations(
        receiver_manifest, [dataclasses.replace(webhook_registration(), local_id=handler)]
    )
    with pytest.raises(PluginValidationError, match="tool_name_limit"):
        sdk.validate_registrations(
            receiver_manifest, [dataclasses.replace(webhook_registration(), local_id=handler + "a")]
        )


def test_legacy_identity_requires_an_exact_host_approved_owner():
    binding = sdk.LegacySourceBinding("example.retained", "DIRECT", "retained:", "SYNTHETIC_SENSOR")
    approved = {"retained": binding}
    assert sdk.resolve_source_binding("example.retained", "retained", approved) == binding
    assert sdk.resolve_source_binding("example.daily") == sdk.LegacySourceBinding(
        "example.daily", "PLUGIN:example.daily", "plugin:example.daily:", "example.daily"
    )
    for plugin, alias, grants in (
        ("example.retained", "retained", None),
        ("example.other", "retained", approved),
        ("example.retained", "unknown", approved),
    ):
        with pytest.raises(PluginValidationError, match="unapproved"):
            sdk.resolve_source_binding(plugin, alias, grants)


def test_legacy_registration_validation_uses_host_binding(receiver_manifest):
    receiver_manifest["id"] = "example.retained"
    receiver_manifest["extensions"] = ["sources"]
    receiver_manifest.pop("public_receivers")
    registration = sdk.Registration(
        "sources", "export", callback, effect="write", legacy_alias="retained"
    )
    with pytest.raises(PluginValidationError, match="unapproved"):
        sdk.validate_registrations(receiver_manifest, [registration])
    sdk.validate_registrations(
        receiver_manifest,
        [registration],
        legacy_bindings={
            "retained": sdk.LegacySourceBinding(
                "example.retained", "DIRECT", "retained:", "SYNTHETIC_SENSOR"
            )
        },
    )


@pytest.mark.parametrize(
    "owner, alias, code, error",
    [
        ("example.retained", None, "SYNTHETIC_SENSOR", "source_code_binding_mismatch"),
        ("example.retained", "retained", "SYNTHETIC_SENSOR", None),
        ("example.other", "retained", "SYNTHETIC_SENSOR", "unapproved_legacy_binding"),
        ("example.retained", "unknown", "SYNTHETIC_SENSOR", "unapproved_legacy_binding"),
        ("example.retained", "retained", "OTHER_SENSOR", "source_code_binding_mismatch"),
        ("example.other", None, "example.other", None),
        ("example.other", None, "GOOGLE", "source_code_binding_mismatch"),
    ],
)
def test_reader_source_code_requires_the_matching_binding(
    receiver_manifest, owner, alias, code, error
):
    receiver_manifest.pop("public_receivers")
    receiver_manifest["id"] = owner
    receiver_manifest["extensions"] = ["sources"]
    registration = sdk.Registration(
        "sources", "daily-view", callback, effect="write", legacy_alias=alias, source_code=code
    )
    bindings = {
        "retained": sdk.LegacySourceBinding(
            "example.retained", "DIRECT", "retained:", "SYNTHETIC_SENSOR"
        )
    }
    if error:
        with pytest.raises(PluginValidationError, match=f"^{error}$"):
            sdk.validate_registrations(receiver_manifest, [registration], legacy_bindings=bindings)
    else:
        sdk.validate_registrations(receiver_manifest, [registration], legacy_bindings=bindings)


async def test_one_normalized_record_can_emit_distinct_projection_keys():
    from app.core.plugin_validation import validate_projection_output

    now = datetime.now(UTC)
    outputs = [
        sdk.ProjectionOutput(
            "steps",
            "walking",
            "raw-version",
            {"start_time": now, "end_time": now, "value": 1, "unit": "count"},
        ),
        sdk.ProjectionOutput(
            "distance",
            "walking-distance",
            "raw-version",
            {"start_time": now, "end_time": now, "value": 2, "unit": "m"},
        ),
    ]
    recorder = Recorder(sdk.ArchiveBatch)
    for output in outputs:
        validate_projection_output(output)
        recorder.project(output.kind, output.values, record_id=output.record_id, key=output.key)
    assert len({call[2]["key"] for call in recorder.calls}) == 2
    assert {call[2]["record_id"] for call in recorder.calls} == {"raw-version"}
    assert len(get_args(sdk.ProjectionKind.__value__)) == 14
    replay = inspect.signature(sdk.Archive.replay).parameters
    assert replay["page_size"].default == 5000
    assert replay["transaction"].default is inspect.Parameter.empty


def test_reader_candidate_identity_and_device_merge_keep_provider_alternatives():
    first = sdk.CandidateKey("SYNTHETIC_SENSOR", "GOOGLE", "same-id")
    second = sdk.CandidateKey("SYNTHETIC_SENSOR", "DIRECT", "same-id")
    holder = sdk.CandidateKey("GARMIN", "GARMIN", "holder")
    assert len({first, second, holder}) == 3
    selection = sdk.SourceSelection((holder,), (first, second), ((first, holder), (second, holder)))
    assert {primary for _, primary in selection.holders} == {holder}
    device = sdk.DeviceCandidate(
        second, "Watch", previous_names=("Old watch",), form_factor="watch"
    )
    merged = sdk.DeviceMerge(first, (first, device.identity), ("GOOGLE", "DIRECT"), None)
    assert merged.providers == ("GOOGLE", "DIRECT")
    availability = sdk.SourceAvailability(
        "SYNTHETIC_SENSOR", "DIRECT", False, sdk.ArchiveBounds(), "empty"
    )
    assert not availability.available


def test_receiver_metadata_allowlist_never_passes_credentials():
    from app.core.plugin_validation import RECEIVER_HEADERS, receiver_headers

    values = receiver_headers(
        [
            *[(name.upper(), "x" * 256) for name in RECEIVER_HEADERS],
            ("Authorization", "Bearer private"),
            ("Cookie", "private"),
            ("Host", "private"),
        ]
    )
    assert set(values) == RECEIVER_HEADERS
    assert all(len(value) == 255 for value in values.values())
    assert "headers" in get_type_hints(sdk.CallContext)
    assert not {"session", "authorization", "cookies"} & get_type_hints(sdk.CallContext).keys()
    assert receiver_headers([("Session-Id", "first"), ("session-id", "second")]) == {
        "session-id": "first"
    }


@pytest.mark.parametrize("kind", get_args(sdk.ProjectionKind.__value__))
def test_all_projection_kinds_have_validated_units_fields_and_provenance(kind):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    now = datetime.now(UTC)
    values: dict = {"start_time": now}
    if kind == "sleep_sessions":
        values.update(end_time=now, stage="deep")
    elif kind == "exercise_sessions":
        values.update(end_time=now, metrics={"sdnn_ms": 42.0})
    else:
        values.update(value=1.0, unit=PROJECTION_UNITS.get(kind, "count"))
        if kind == "scalar_metrics":
            values["metric_type"] = "example"
        elif kind in {"steps", "distance", "energy_expenditure"}:
            values["end_time"] = now
    output = sdk.ProjectionOutput(
        kind, "output-key", "raw-version", cast(sdk.ProjectionValues, values)
    )
    validate_projection_output(output)
    for invalid in (
        {**values, "provider": "APPLE"},
        {**values, "start_time": now.replace(tzinfo=None)},
        {key: val for key, val in values.items() if key != "start_time"},
    ):
        with pytest.raises(PluginValidationError):
            validate_projection_output(dataclasses.replace(output, values=invalid))


@pytest.mark.parametrize(
    "values",
    [
        {"value": float("nan"), "unit": "count"},
        {"value": True, "unit": "count"},
        {"value": 1, "unit": "kg"},
    ],
)
def test_projection_rejects_nonfinite_boolean_and_wrong_unit(values):
    from app.core.plugin_validation import validate_projection_output

    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(
                "steps",
                "output",
                "version",
                cast(
                    sdk.ProjectionValues,
                    {"start_time": datetime.now(UTC), "end_time": datetime.now(UTC), **values},
                ),
            )
        )


@pytest.mark.parametrize("kind", ["steps", "distance", "energy_expenditure"])
@pytest.mark.parametrize("end", ["missing", "null", "naive", "reversed"])
def test_activity_projection_requires_valid_end_time(kind, end):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    values = {"start_time": now, "value": 1.0, "unit": PROJECTION_UNITS[kind]}
    if end != "missing":
        values["end_time"] = {
            "null": None,
            "naive": now.replace(tzinfo=None),
            "reversed": now - timedelta(seconds=1),
        }[end]
    code = {"missing": "required", "null": "time", "naive": "time", "reversed": "interval"}
    with pytest.raises(PluginValidationError, match=f"projection_{code[end]}"):
        validate_projection_output(
            sdk.ProjectionOutput(kind, "output", "raw-version", cast(sdk.ProjectionValues, values))
        )


@pytest.mark.parametrize("kind", ["steps", "distance", "energy_expenditure"])
@pytest.mark.parametrize("seconds", [0, 3600])
def test_activity_projection_retains_interval_and_scalar_fields(kind, seconds):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    values: sdk.ProjectionValues = {
        "start_time": now,
        "end_time": now + timedelta(seconds=seconds),
        "value": 1.0,
        "unit": PROJECTION_UNITS[kind],
    }
    original = values.copy()
    output = sdk.ProjectionOutput(kind, "output", "raw-version", values)
    validate_projection_output(output)
    assert output.values == original
    for field in ("value", "unit"):
        incomplete = {key: value for key, value in values.items() if key != field}
        with pytest.raises(PluginValidationError, match="projection_required"):
            validate_projection_output(dataclasses.replace(output, values=incomplete))


@pytest.mark.parametrize("kind", get_args(sdk.ProjectionKind.__value__))
@pytest.mark.parametrize("reversed_interval", [False, True])
def test_projection_intervals_compare_instants_across_the_repeated_hour(kind, reversed_interval):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    zone = ZoneInfo("Europe/Brussels")
    start = datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=0)
    end = datetime(2026, 10, 25, 2, 15, tzinfo=zone, fold=1)
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(minutes=30)
    if reversed_interval:
        start, end = end, start
    values: dict = {"start_time": start, "end_time": end}
    if kind == "sleep_sessions":
        values["stage"] = "deep"
    elif kind != "exercise_sessions":
        values.update(value=1.0, unit=PROJECTION_UNITS.get(kind, "count"))
        if kind == "scalar_metrics":
            values["metric_type"] = "example"
    output = sdk.ProjectionOutput(kind, "output", "raw-version", cast(sdk.ProjectionValues, values))
    if reversed_interval:
        with pytest.raises(PluginValidationError, match="projection_interval"):
            validate_projection_output(output)
    else:
        validate_projection_output(output)


@pytest.mark.parametrize("calories", [None, 100.0])
@pytest.mark.parametrize("distance", [None, 500.0])
def test_projected_workout_preserves_missing_optional_measurements(calories, distance):
    from app.core.plugin_validation import validate_projection_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    values: sdk.ProjectionValues = {
        "start_time": now,
        "end_time": now + timedelta(minutes=45),
        "exercise_type": "Yoga",
        "duration_seconds": 2700.0,
        "calories_kcal": calories,
        "distance_meters": distance,
    }
    original = values.copy()
    output = sdk.ProjectionOutput("exercise_sessions", "workout", "raw-version", values)
    validate_projection_output(output)
    assert output.values == original
    omitted = {key: value for key, value in values.items() if value is not None}
    validate_projection_output(dataclasses.replace(output, values=omitted))


@pytest.mark.parametrize("field", ["calories_kcal", "distance_meters"])
@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "100"])
def test_workout_optional_measurements_reject_invalid_nonnull_numbers(field, value):
    from app.core.plugin_validation import validate_projection_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    values = {"start_time": now, "end_time": now, field: value}
    with pytest.raises(PluginValidationError, match="projection_number"):
        validate_projection_output(
            sdk.ProjectionOutput(
                "exercise_sessions", "workout", "raw-version", cast(sdk.ProjectionValues, values)
            )
        )


@pytest.mark.parametrize(
    "kind,extra",
    [
        ("heart_rate_variability", {"metrics": {"sdnn_ms": 42.0}}),
        ("heart_rate_variability", {"unit": "ms", "metrics": {"sdnn_ms": 42.0}}),
        ("heart_rate_variability", {"value": 20.0, "unit": "ms", "metrics": {"sdnn_ms": 42.0}}),
        ("temperature", {"value": 36.5, "unit": "degC", "metric_type": "example:body-temperature"}),
        (
            "temperature",
            {"value": 36.0, "unit": "degC", "metric_type": "example:sensor-temperature"},
        ),
        (
            "sleep_sessions",
            {
                "stage": "night",
                "duration_seconds": 25200.0,
                "deep_sleep_seconds": 3600.0,
                "light_sleep_seconds": 16200.0,
                "rem_sleep_seconds": 5400.0,
                "awake_seconds": 1800.0,
                "efficiency": None,
            },
        ),
        (
            "sleep_sessions",
            {
                "stage": "core",
                "duration_seconds": 1800.0,
                "deep_sleep_seconds": None,
                "light_sleep_seconds": 1800.0,
                "rem_sleep_seconds": None,
                "awake_seconds": None,
                "efficiency": None,
            },
        ),
        ("sleep_sessions", {"stage": "night", "duration_seconds": None}),
    ],
)
def test_projection_values_preserve_sdnn_temperature_and_sleep(kind, extra):
    from app.core.plugin_validation import validate_projection_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    values = {"start_time": now, **extra}
    if kind == "sleep_sessions":
        values["end_time"] = now + timedelta(hours=8)
    original = values.copy()
    output = sdk.ProjectionOutput(kind, "output", "raw-version", cast(sdk.ProjectionValues, values))
    validate_projection_output(output)
    assert output.values == original  # No loss or SDNN-to-RMSSD relabeling.
    assert set(values) <= get_type_hints(sdk.ProjectionValues).keys()


@pytest.mark.parametrize(
    "kind,extra",
    [
        (
            "respiratory_rate",
            {
                "value": 14.5,
                "unit": "breaths/min",
                "metric_type": "example:respiratory-rate",
            },
        ),
        (
            "vo2_max",
            {
                "value": 44.1,
                "unit": "ml/kg/min",
                "metric_type": "example:vo2-max",
            },
        ),
        (
            "scalar_metrics",
            {
                "value": None,
                "unit": None,
                "metric_type": "example:standing-category",
                "attributes": {"value": "standing"},
            },
        ),
    ],
)
def test_respiratory_vo2_and_category_projection_rows(kind, extra):
    from app.core.plugin_validation import validate_projection_output

    now = datetime(2026, 11, 6, 6, tzinfo=UTC)
    values = {"start_time": now, "end_time": now + timedelta(hours=1), **extra}
    original = values.copy()
    output = sdk.ProjectionOutput(kind, "output", "raw-version", cast(sdk.ProjectionValues, values))
    validate_projection_output(output)
    assert output.values == original
    assert set(values) <= get_type_hints(sdk.ProjectionValues).keys()


@pytest.mark.parametrize("kind", ["respiratory_rate", "vo2_max", "scalar_metrics"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("metric_type", None),
        ("metric_type", ""),
        ("value", True),
        ("value", float("nan")),
        ("value", float("inf")),
    ],
)
def test_extended_projection_kinds_keep_strict_scalar_validation(kind, field, value):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    values = {
        "start_time": datetime.now(UTC),
        "value": 1.0,
        "unit": PROJECTION_UNITS.get(kind, "count"),
        "metric_type": "example",
        field: value,
    }
    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(kind, "key", "raw-version", cast(sdk.ProjectionValues, values))
        )


@pytest.mark.parametrize(
    "attributes", [None, [], {"value": float("nan")}, {"value": object()}, {"value": "x" * 8193}]
)
def test_category_projection_attributes_must_be_bounded_json_objects(attributes):
    from app.core.plugin_validation import validate_projection_output

    values = {
        "start_time": datetime.now(UTC),
        "value": None,
        "unit": None,
        "metric_type": "category",
        "attributes": attributes,
    }
    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(
                "scalar_metrics", "key", "raw-version", cast(sdk.ProjectionValues, values)
            )
        )


@pytest.mark.parametrize("kind", ["respiratory_rate", "vo2_max", "steps", "temperature"])
@pytest.mark.parametrize(
    "extra", [{"value": None}, {"unit": None}, {"attributes": {"value": "category"}}]
)
def test_category_nulls_and_attributes_do_not_relax_dedicated_measurements(kind, extra):
    from app.core.plugin_validation import PROJECTION_UNITS, validate_projection_output

    values = {
        "start_time": datetime.now(UTC),
        "end_time": datetime.now(UTC),
        "value": 1.0,
        "unit": PROJECTION_UNITS[kind],
        **extra,
    }
    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(kind, "key", "raw-version", cast(sdk.ProjectionValues, values))
        )


@pytest.mark.parametrize("number", [True, float("nan"), float("inf"), "42", None])
def test_sdnn_projection_rejects_invalid_numbers_without_requiring_rmssd(number):
    from app.core.plugin_validation import validate_projection_output

    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(
                "heart_rate_variability",
                "sdnn",
                "raw-version",
                {"start_time": datetime.now(UTC), "metrics": {"sdnn_ms": number}},
            )
        )


@pytest.mark.parametrize(
    "field",
    [
        "duration_seconds",
        "deep_sleep_seconds",
        "light_sleep_seconds",
        "rem_sleep_seconds",
        "awake_seconds",
        "efficiency",
    ],
)
@pytest.mark.parametrize("number", [True, float("nan"), float("inf"), "42"])
def test_sleep_summary_fields_keep_strict_numeric_validation(field, number):
    from app.core.plugin_validation import validate_projection_output

    now = datetime.now(UTC)
    values = {"start_time": now, "end_time": now, "stage": "night", field: number}
    with pytest.raises(PluginValidationError):
        validate_projection_output(
            sdk.ProjectionOutput(
                "sleep_sessions", "night", "raw-version", cast(sdk.ProjectionValues, values)
            )
        )


@pytest.mark.parametrize("kind", ["steps", "heart_rate", "exercise_sessions"])
def test_additional_projection_fields_remain_scoped_to_their_kinds(kind):
    from app.core.plugin_validation import validate_projection_output

    now = datetime.now(UTC)
    for extra in ({"deep_sleep_seconds": 60.0}, {"metric_type": "example:body-temperature"}):
        values = {"start_time": now, "end_time": now, "value": 1.0, "unit": "count", **extra}
        with pytest.raises(PluginValidationError, match="projection_fields"):
            validate_projection_output(
                sdk.ProjectionOutput(kind, "key", "raw-version", cast(sdk.ProjectionValues, values))
            )


def storage_projection(kind, field, value):
    from app.core.plugin_validation import PROJECTION_UNITS

    now = datetime.now(UTC)
    values: dict = {"start_time": now, "end_time": now}
    if kind == "sleep_sessions":
        values["stage"] = "night"
    elif kind != "exercise_sessions":
        values.update(value=1.0, unit=PROJECTION_UNITS.get(kind, "count"))
        if kind == "scalar_metrics":
            values["metric_type"] = "example"
    values[field] = value
    return sdk.ProjectionOutput(kind, "key", "raw-version", cast(sdk.ProjectionValues, values))


@pytest.mark.parametrize(
    "kind, field, width",
    [
        ("scalar_metrics", "metric_type", 128),
        ("scalar_metrics", "unit", 64),
        ("temperature", "metric_type", 128),
        ("respiratory_rate", "metric_type", 128),
        ("vo2_max", "metric_type", 64),
        ("exercise_sessions", "exercise_type", 128),
    ],
)
def test_projection_strings_fit_storage_columns(kind, field, width):
    from app.core.plugin_validation import validate_projection_output

    validate_projection_output(storage_projection(kind, field, "💜" * width))
    with pytest.raises(PluginValidationError, match="^projection_string$"):
        validate_projection_output(storage_projection(kind, field, "💜" * (width + 1)))


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize(
    "kind, field, precision, scale",
    [
        ("steps", "value", 20, 3),
        ("distance", "value", 18, 5),
        ("energy_expenditure", "value", 18, 5),
        ("heart_rate", "value", 10, 3),
        ("resting_heart_rate", "value", 10, 3),
        ("heart_rate_variability", "value", 12, 4),
        ("respiratory_rate", "value", 10, 4),
        ("vo2_max", "value", 12, 4),
        ("weight", "value", 12, 5),
        ("temperature", "value", 10, 4),
        ("scalar_metrics", "value", 24, 8),
        ("sleep_sessions", "duration_seconds", 14, 3),
        ("sleep_sessions", "deep_sleep_seconds", 14, 3),
        ("sleep_sessions", "light_sleep_seconds", 14, 3),
        ("sleep_sessions", "rem_sleep_seconds", 14, 3),
        ("sleep_sessions", "awake_seconds", 14, 3),
        ("sleep_sessions", "efficiency", 8, 3),
        ("exercise_sessions", "duration_seconds", 14, 3),
        ("exercise_sessions", "calories_kcal", 14, 4),
        ("exercise_sessions", "distance_meters", 16, 4),
    ],
)
def test_projection_numbers_fit_storage_columns(kind, field, precision, scale, sign):
    from app.core.plugin_validation import validate_projection_output

    stop = 10 ** (precision - scale)
    maximum = Decimal(stop) - Decimal(10) ** -scale
    inside = float(maximum)
    if Decimal(str(inside)) > maximum:
        inside = nextafter(inside, 0)
    outside = nextafter(inside, inf)
    assert Decimal(str(inside)) <= maximum < Decimal(str(outside))
    for value in (stop - 1, inside):
        validate_projection_output(storage_projection(kind, field, sign * value))
    for value in (stop, outside):
        with pytest.raises(PluginValidationError, match="^projection_range$"):
            validate_projection_output(storage_projection(kind, field, sign * value))


def test_projection_rejects_review_heart_rate_overflow():
    from app.core.plugin_validation import validate_projection_output

    with pytest.raises(PluginValidationError, match="^projection_range$"):
        validate_projection_output(storage_projection("heart_rate", "value", 1e30))


@pytest.mark.parametrize("invalid", ["\x00", "\ud800", "\udfff"])
@pytest.mark.parametrize("field", ["key", "record_id", "metric_type", "unit"])
def test_projection_rejects_nonpersistable_identifiers_and_text(invalid, field):
    from app.core.plugin_validation import validate_projection_output

    output = storage_projection("scalar_metrics", "metric_type", "measurement")
    if field in {"key", "record_id"}:
        output = dataclasses.replace(output, **{field: "before" + invalid + "after"})
    else:
        output = dataclasses.replace(output, values={**output.values, field: "a" + invalid})
    with pytest.raises(PluginValidationError, match="projection_identity|projection_string"):
        validate_projection_output(output)


@pytest.mark.parametrize("invalid", ["\x00", "\ud800", "\udfff"])
@pytest.mark.parametrize("field", ["attributes", "metrics", "scalar_summary", "activity_summary"])
@pytest.mark.parametrize("location", ["key", "value"])
def test_projection_rejects_nonpersistable_nested_json_text(invalid, field, location):
    from app.core.plugin_validation import validate_projection_output

    nested = {"bad" + invalid: "value"} if location == "key" else {"key": "bad" + invalid}
    kind = "scalar_metrics" if field == "attributes" else "exercise_sessions"
    output = storage_projection(kind, field, {"nested": [nested]})
    with pytest.raises(PluginValidationError, match="projection_string|invalid_utf8"):
        validate_projection_output(output)


def test_projection_preserves_valid_non_ascii_and_supplementary_text():
    from app.core.plugin_validation import validate_projection_output

    text = "ölçüm-\U0001f49a"
    output = storage_projection("scalar_metrics", "metric_type", text)
    output = dataclasses.replace(
        output, key=text, record_id=text, values={**output.values, "attributes": {text: [text]}}
    )
    validate_projection_output(output)


def test_documented_heart_minute_contract_retains_all_preferred_samples_and_fills_gaps():
    from app.services.identities import Policy, resolve_samples

    now = datetime(2026, 1, 1, tzinfo=UTC)
    preferred = sdk.HeartRead(
        [(now, 60.0, "FITBIT"), (now + timedelta(seconds=30), 62.0, "FITBIT")],
        "FITBIT",
        resolve_minutes=True,
    )
    later = sdk.HeartRead(
        [
            (now + timedelta(seconds=15), 90.0, "GARMIN"),
            (now + timedelta(minutes=1), 65.0, "GARMIN"),
            (now + timedelta(minutes=1, seconds=30), 66.0, "GARMIN"),
        ],
        "GARMIN",
        resolve_minutes=True,
    )
    series = {
        read.summary_source: [(moment, value) for moment, value, _ in read.samples]
        for read in (preferred, later)
        if read.summary_source is not None
    }
    kept, minutes = resolve_samples(series, policy=Policy())
    assert kept == preferred.samples + later.samples[1:]
    assert minutes == {"FITBIT": 1, "GARMIN": 1}
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text()
    assert "fill only missing minutes from later readers" in standard
    assert "one timestamp-deduplicated sample per minute" not in standard


def test_receiver_handler_underscore_and_maximum_length_are_literal(receiver_manifest):
    for handler in ("health_auto_export", "a" * 48):
        receiver_manifest["public_receivers"][0]["handler"] = handler
        sdk.validate_registrations(
            receiver_manifest,
            [
                sdk.Registration(
                    "webhooks",
                    handler,
                    callback,
                    effect="write",
                    webhook=sdk.WebhookRegistration("receiver_token", 33554432),
                )
            ],
        )


def test_frontend_upload_contract_exposes_byte_progress_callback_shape():
    progress = []
    options: sdk.UploadOptions = {"onProgress": progress.append, "signal": object()}
    host = Recorder(sdk.FrontendHost)
    host.upload("/imports/file", b"synthetic", options)
    options["onProgress"]({"completed": 4, "total": None})
    options["onProgress"]({"completed": 9, "total": 9})
    assert progress == [{"completed": 4, "total": None}, {"completed": 9, "total": 9}]
    assert {"timezone", "locale"} <= get_type_hints(sdk.FrontendHost).keys()
    assert "summary" in get_type_hints(sdk.ImportProgress)
    assert inspect.signature(sdk.FrontendHost.upload).return_annotation is sdk.ImportSummary


def test_frontend_mount_and_host_helpers_follow_public_signatures():
    host = Recorder(sdk.FrontendHost)
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text()
    mount = standard.split("export function mount(root, host)", 1)[1].split("```", 1)[0]
    (key,) = re.findall(r"host\.t\('([^']+)'\)", mount)
    host.t(key)
    host.api("/status", {"method": "GET"})
    host.subscribe(lambda selection: None)
    host.operation(sdk.OperationId("import"))
    host.requestLayout()
    assert [call[0] for call in host.calls] == [
        "t",
        "api",
        "subscribe",
        "operation",
        "requestLayout",
    ]
    assert get_type_hints(sdk.FrontendHost)["slot"] is Slot
    assert inspect.iscoroutinefunction(sdk.FrontendHost.api)


def test_sdk_public_type_imports_preserve_the_implementing_objects():
    from app.core import plugin_types

    namespace = {}
    exec("from app.core.plugin_sdk import *", namespace)
    for name in (
        "DEFAULT_BUDGETS",
        "ArchiveBounds",
        "ArchiveDigest",
        "ArchivedRecord",
        "Budgets",
        "ByteProgress",
        "Candidate",
        "CandidateHandle",
        "CandidateIdentity",
        "CandidateKey",
        "CatalogSnapshot",
        "ConfigurationRequirements",
        "DailyRead",
        "DailyValue",
        "DeviceCandidate",
        "DeviceMerge",
        "Effect",
        "ExtensionKind",
        "HeartRead",
        "ImportProgress",
        "ImportSummary",
        "JsonObject",
        "JsonValue",
        "LegacySourceBinding",
        "Localized",
        "Manifest",
        "MetricResult",
        "OperationId",
        "PayloadReceipt",
        "PluginId",
        "ProjectionKind",
        "ProjectionOutput",
        "ProjectionValues",
        "PublicReceiver",
        "RawRecord",
        "ReadWindow",
        "RecordReceipt",
        "RegistryIdentity",
        "SourceAvailability",
        "SourceCandidate",
        "SourceSelection",
        "SyncEvent",
        "UploadOptions",
        "WebhookRegistration",
        "WorkoutRecord",
    ):
        assert name in sdk.__all__
        assert namespace[name] is getattr(sdk, name) is getattr(plugin_types, name)


def test_projection_rejects_excess_fields_before_visiting_keys():
    from app.core.plugin_validation import validate_projection_output

    class UnvisitedFields(dict):
        def __iter__(self):
            raise AssertionError("oversized fields must be rejected before iterating")

    field_count = len(sdk.ProjectionValues.__annotations__) + 1
    values = UnvisitedFields.fromkeys(f"field_{number}" for number in range(field_count))
    output = sdk.ProjectionOutput(
        "heart_rate", "measurement", "event", cast(sdk.ProjectionValues, values)
    )
    with pytest.raises(PluginValidationError, match="^projection_fields$"):
        validate_projection_output(output)


def test_projection_bounds_aggregate_nodes_in_aliased_nested_json():
    from app.core.plugin_validation import validate_projection_output

    branch = [0] * 100
    with pytest.raises(PluginValidationError, match="node_limit"):
        validate_projection_output(
            storage_projection("scalar_metrics", "attributes", {"tree": [branch] * 101})
        )


def test_projection_bounds_aggregate_utf8_and_escaped_json_bytes():
    from app.core.plugin_validation import validate_projection_output

    for text in ("ö" * 4096, "\n" * 8192):
        with pytest.raises(PluginValidationError, match="value_bytes_limit"):
            validate_projection_output(
                storage_projection("scalar_metrics", "attributes", {"tree": [text] * 129})
            )


def test_projection_budget_is_shared_by_all_summary_fields():
    from app.core.plugin_validation import validate_projection_output

    output = storage_projection("exercise_sessions", "metrics", {"tree": [0] * 4000})
    values = dict(output.values)
    values["scalar_summary"] = values["activity_summary"] = values["metrics"]
    with pytest.raises(PluginValidationError, match="node_limit"):
        validate_projection_output(
            dataclasses.replace(output, values=cast(sdk.ProjectionValues, values))
        )


@pytest.mark.parametrize("sign", [1, -1])
def test_projection_nested_integer_size_is_bounded_before_serialization(sign):
    from app.core.plugin_validation import validate_projection_output

    accepted = sign * (2**256 - 1)
    validate_projection_output(
        storage_projection("scalar_metrics", "attributes", {"count": accepted})
    )
    for number in (sign * 2**256, sign * 10**5000):
        with pytest.raises(PluginValidationError, match="integer_limit"):
            validate_projection_output(
                storage_projection("scalar_metrics", "attributes", {"count": number})
            )


def test_projection_accepts_substantial_bounded_summary_without_mutating_it():
    from app.core.plugin_validation import validate_projection_output

    attributes = {"tree": [["ö" * 100] * 10 for _ in range(10)]}
    output = storage_projection("scalar_metrics", "attributes", attributes)
    validate_projection_output(output)
    assert output.values.get("attributes") is attributes


@pytest.mark.parametrize("reader", [False, True])
@pytest.mark.parametrize("body,rate", [(1.0, 1.0), (33554432.0, 30.0), (268435456.0, 1000.0)])
def test_integral_receiver_budgets_round_trip_from_checker_to_sdk(
    receiver_manifest, reader, body, rate
):
    from app.core.plugin_manifest import read_manifest, validate_manifest

    receiver_manifest["public_receivers"][0].update(max_body_bytes=body, requests_per_minute=rate)
    manifest = (
        read_manifest(json.dumps(receiver_manifest).encode(), format="json")
        if reader
        else validate_manifest(receiver_manifest)
    )
    descriptor = manifest.get("public_receivers", [])[0]
    assert type(descriptor["max_body_bytes"]) is int
    assert type(descriptor["requests_per_minute"]) is int
    sdk.validate_registrations(
        manifest,
        [
            webhook_registration(
                max_body_bytes=descriptor["max_body_bytes"],
                requests_per_minute=descriptor["requests_per_minute"],
            )
        ],
    )
    assert type(receiver_manifest["public_receivers"][0]["requests_per_minute"]) is float


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_body_bytes", 1.5),
        ("requests_per_minute", 30.5),
        ("max_body_bytes", True),
        ("requests_per_minute", True),
    ],
)
def test_receiver_budget_normalization_never_truncates_or_accepts_booleans(
    receiver_manifest, field, value
):
    from app.core.plugin_manifest import validate_manifest

    receiver_manifest["public_receivers"][0][field] = value
    with pytest.raises(PluginValidationError, match="schema_type"):
        validate_manifest(receiver_manifest)
