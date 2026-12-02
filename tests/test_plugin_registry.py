import json
from copy import deepcopy
from pathlib import Path

import pytest

from app.core.plugin_types import LegacySourceBinding
from app.core.plugin_validation import PluginValidationError
from app.services.operations.plugin_registry import (
    PluginRegistry,
    RegistrationBuilder,
    restore_descriptors,
    worker_descriptors,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "docs/plugins/examples"
LABEL = {"en": "Example", "tr": "Örnek"}
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


async def callback(*args):
    return None


def builder(kinds, *, receiver=False, plugin_id=None, **kwargs):
    manifest = json.loads(
        (EXAMPLES / ("manifest-receiver.json" if receiver else "manifest.json")).read_text()
    )
    manifest["extensions"] = kinds
    if "frontend" not in kinds:
        manifest.pop("frontend", None)
    if plugin_id:
        manifest["id"] = plugin_id
    manifest["permissions"]["outbound_hosts"] = ["api.example.org"]
    defaults = {"settings": {}, "resources": object(), "work": object()}
    return RegistrationBuilder(manifest, **(defaults | kwargs))


def add_receiver(ctx):
    ctx.webhooks.add(
        "ingest", callback, secret="receiver_token", max_body_bytes=33554432, requests_per_minute=30
    )


def test_setup_is_private_sealed_published_and_withdrawn_atomically():
    registry = PluginRegistry()
    pending = builder(["webhooks"], receiver=True)
    add_receiver(pending.context)
    assert pending.context.secrets.declared("receiver_token")
    assert not hasattr(pending.context.secrets, "read")
    assert not pending.context.secrets.declared("unknown")
    sealed = pending.seal()
    assert registry.snapshot() == {}
    assert sealed.receivers[0]["path"] == "/webhooks/example-hook"
    with pytest.raises(TypeError):
        sealed.receivers[0]["secret"] = "changed"
    with pytest.raises(PluginValidationError, match="closed"):
        add_receiver(pending.context)
    with pytest.raises(PluginValidationError, match="closed"):
        pending.seal()
    registry.preflight(sealed)
    registry.publish(sealed)
    old_view = registry.snapshot()
    with pytest.raises(TypeError):
        old_view[sealed.plugin_id] = None
    assert registry.withdraw(sealed.plugin_id) is sealed
    assert registry.snapshot() == {} and old_view[sealed.plugin_id] is sealed
    assert registry.withdraw(sealed.plugin_id) is None


def test_registered_signatures_capture_every_interface_without_executing_callbacks():
    kinds = [
        "routes",
        "jobs",
        "sources",
        "imports",
        "webhooks",
        "exporters",
        "senders",
        "metrics",
        "umay_tools",
    ]
    options = {"theme": {"selected": ["first"]}}
    pending = builder(kinds, receiver=True, settings=options)
    c = pending.context
    options["theme"]["selected"].append("changed")
    assert c.settings["theme"]["selected"] == ("first",)
    label = dict(LABEL)
    schema = deepcopy(SCHEMA)
    c.routes.add("POST", "/days/{date}/run", callback, input_schema=schema)
    c.sources.add("pull", pull=callback, label=label)
    c.readers.add(
        "daily",
        source_code=c.plugin_id,
        label=label,
        daily=callback,
        devices=callback,
        duplicate_policy=lambda x: x,
    )
    c.normalizers.add("rebuild", callback)
    c.events.subscribe("sync.completed", callback)
    c.jobs.add("refresh", callback, cron={"hour": "7", "minute": "15"})
    c.imports.add(
        "file",
        callback,
        media_types=["text/xml"],
        max_upload_bytes=1024,
        max_uncompressed_bytes=4096,
    )
    c.exporters.add("json", callback)
    c.senders.add("summary", callback, hosts=["api.example.org"])
    c.metrics.add("score", callback, method_version="test/1", unit="score")
    c.umay.add("explain", callback, description=label, input_schema=schema)
    add_receiver(c)
    label["en"] = "Changed"
    schema["properties"]["new"] = {}
    result = pending.seal()
    items = {entry.interface: entry for entry in result.descriptors}
    assert set(items) == {
        "routes",
        "sources",
        "readers",
        "normalizers",
        "jobs",
        "events",
        "imports",
        "webhooks",
        "exporters",
        "senders",
        "metrics",
        "umay",
    }
    assert items["routes"].options["input_schema"]["properties"] == {}
    assert items["routes"].registration.effect == "write"
    assert items["routes"].options["path"] == "/days/{date}/run"
    assert items["readers"].options["daily"] is callback
    assert items["readers"].binding.plugin_id == result.plugin_id
    assert items["sources"].options["label"]["en"] == LABEL["en"]
    assert items["jobs"].options["cron"]["minute"] == "15"
    assert items["events"].registration.kind == "jobs"
    assert items["senders"].registration.hosts == ("api.example.org",)
    assert items["webhooks"].registration.webhook.max_body_bytes == 33554432


def test_manifest_and_sdk_authority_rejects_invalid_candidates_and_keeps_previous_registry():
    registry = PluginRegistry()
    prior = builder(["routes"])
    prior.context.routes.add("GET", "/status", callback)
    registry.publish(prior.seal())
    view = registry.snapshot()
    pending = builder(["routes", "webhooks"], receiver=True)
    pending.context.routes.add("GET", "/status", callback)
    with pytest.raises(PluginValidationError, match="missing"):
        pending.seal()
    pending = builder(["webhooks"], receiver=True)
    pending.context.webhooks.add("ingest", callback, secret="receiver_token")
    with pytest.raises(PluginValidationError, match="mismatch"):
        pending.seal()
    pending = builder(["senders"])
    pending.context.senders.add("send", callback, hosts=["unlisted.example.org"])
    with pytest.raises(PluginValidationError, match="undeclared_sender_host"):
        pending.seal()
    pending = builder(["routes"])
    with pytest.raises(PluginValidationError, match="undeclared_registration"):
        pending.context.exporters.add("unlisted", callback)
    assert registry.snapshot() is view


def test_alias_binding_and_shared_registration_namespace():
    alias = LegacySourceBinding("example.daily", "RETAINED", "retained:", "RETAINED_SOURCE")
    pending = builder(["sources"], legacy_bindings={"old": alias})
    pending.context.readers.add(
        "stored", source_code=alias.source_code, legacy_alias="old", label=LABEL, daily=callback
    )
    assert pending.seal().descriptors[0].binding == alias
    pending = builder(["sources"])
    with pytest.raises(PluginValidationError, match="unapproved"):
        pending.context.sources.add("old", label=LABEL, pull=callback, legacy_alias="old")
    pending.context.sources.add("same", label=LABEL, pull=callback)
    pending.context.readers.add(
        "same", label=LABEL, source_code=pending.context.plugin_id, daily=callback
    )
    with pytest.raises(PluginValidationError, match="collision"):
        pending.seal()


def test_cross_plugin_collisions_and_independent_snapshot_replacement():
    registry = PluginRegistry()

    def candidate(owner, local_id):
        b = builder(["umay_tools"], plugin_id=owner)
        b.context.umay.add(local_id, callback, description=LABEL, input_schema=SCHEMA)
        return b.seal()

    first = candidate("aa.bb", "cc-run")
    other = candidate("aa.bb-cc", "run")
    registry.publish(first)
    with pytest.raises(PluginValidationError, match="collision"):
        registry.preflight(other)
    with pytest.raises(PluginValidationError, match="collision"):
        registry.publish(other)
    assert registry.snapshot() == {first.plugin_id: first}
    second = candidate("aa.bb", "summary")
    registry.publish(second)
    registry.publish(other)
    registry.withdraw(first.plugin_id)
    assert set(registry.snapshot()) == {other.plugin_id}
    registry.clear()
    assert not registry.snapshot()


@pytest.mark.parametrize(
    "method,path", [("GET", "/../bad"), ("GET", "//host"), ("GET", "/a/{x}/{x}"), ("TRACE", "/ok")]
)
def test_route_registration_requires_local_path_and_explicit_method(method, path):
    with pytest.raises(PluginValidationError):
        builder(["routes"]).context.routes.add(method, path, callback)


def test_duplicate_route_shape_and_invalid_job_or_reader_callbacks():
    pending = builder(["routes"])
    pending.context.routes.add("GET", "/{sample}", callback)
    pending.context.routes.add("GET", "/{point}", callback)
    with pytest.raises(PluginValidationError, match="collision"):
        pending.seal()
    pending = builder(["jobs", "sources", "metrics"])
    with pytest.raises(PluginValidationError, match="schedule"):
        pending.context.jobs.add("duplicate", callback, interval_seconds=60, cron={"minute": "1"})
    with pytest.raises(PluginValidationError, match="limit"):
        pending.context.jobs.add("fast", callback, interval_seconds=59)
    with pytest.raises(PluginValidationError, match="reader_callback"):
        pending.context.readers.add("empty", label=LABEL, source_code="example.daily")
    with pytest.raises(PluginValidationError, match="sync_policy"):
        pending.context.readers.add(
            "daily",
            label=LABEL,
            source_code="example.daily",
            daily=callback,
            merge_devices=callback,
        )
    with pytest.raises(PluginValidationError, match="async_callback"):
        pending.context.metrics.add("invalid", lambda: None, method_version="x", unit="x")


def test_builder_matches_the_complete_verified_manifest():
    manifest = json.loads((EXAMPLES / "manifest.json").read_text())
    candidate = RegistrationBuilder(manifest, settings={}, resources=object(), work=object())
    equal = deepcopy(manifest)
    assert candidate.matches_manifest(equal)
    manifest["extensions"].remove("frontend")
    assert not candidate.matches_manifest(manifest)
    assert candidate.matches_manifest(equal)


def test_manifest_match_distinguishes_boolean_and_numeric_fields():
    manifest = json.loads((EXAMPLES / "manifest.json").read_text())
    candidate = RegistrationBuilder(manifest, settings={}, resources=object(), work=object())
    changed = deepcopy(manifest)
    changed["permissions"]["secrets"] = int(manifest["permissions"]["secrets"])
    assert not candidate.matches_manifest(changed)


@pytest.mark.parametrize("metrics", [(), ("steps", "steps"), ("invented",), "steps", ([],)])
def test_daily_metric_declaration_has_a_fixed_error(metrics):
    pending = builder(["sources"])
    with pytest.raises(PluginValidationError, match="^invalid_daily_metrics$"):
        pending.context.readers.add(
            "fixture",
            source_code=pending.context.plugin_id,
            label=LABEL,
            daily=callback,
            daily_metrics=metrics,
        )


def test_daily_metric_declaration_requires_daily_callback():
    pending = builder(["sources"])
    with pytest.raises(PluginValidationError, match="^invalid_daily_metrics$"):
        pending.context.readers.add(
            "fixture",
            source_code=pending.context.plugin_id,
            label=LABEL,
            heart_rate=callback,
            daily_metrics=("steps",),
        )


@pytest.mark.parametrize(
    "declared", [None, ["resting_bpm", "hrv_ms", "steps", "spo2", "sleep_seconds"]]
)
def test_daily_metric_declaration_round_trips_with_legacy_omission(declared):
    pending = builder(["sources"])
    registered = tuple(declared) if declared is not None else None
    pending.context.readers.add(
        "fixture",
        source_code=pending.context.plugin_id,
        label=LABEL,
        daily=callback,
        daily_metrics=declared,
    )
    if declared is not None:
        declared.clear()
    documents, callbacks = worker_descriptors(pending.seal())
    [document] = documents
    assert ("daily_metrics" in document["opts"]) is (registered is not None)
    if registered is not None:
        assert document["opts"]["daily_metrics"] == list(registered)
    restored = restore_descriptors(builder(["sources"]), documents, callbacks.__getitem__)
    assert restored.descriptors[0].options.get("daily_metrics") == registered
    document["opts"]["daily_metrics"] = ["steps", "unknown"]
    with pytest.raises(PluginValidationError, match="^invalid_daily_metrics$"):
        restore_descriptors(builder(["sources"]), documents, callbacks.__getitem__)
