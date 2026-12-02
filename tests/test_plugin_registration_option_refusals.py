"""Registration options, restored worker descriptors and registry publication refusals."""

import pytest
from test_plugin_registry import LABEL, SCHEMA, builder, callback

from app.core.plugin_validation import PluginValidationError
from app.services.operations.plugin_registry import (
    PluginRegistry,
    restore_descriptors,
    route_id,
    worker_descriptors,
)


class AsyncCallable:
    async def __call__(self, *args):
        return None


@pytest.mark.parametrize(
    "path",
    ["relative", "/query?x=1", "/frag#x", "/back\\slash", "/enc%2F", "/a/./b", "/a/{1bad}", 7],
)
def test_route_paths_must_be_plain_local_shapes(path):
    with pytest.raises(PluginValidationError, match="^registration_route$"):
        route_id("GET", path)


def test_root_route_and_parameter_renaming_share_one_identity():
    assert route_id("GET", "/").startswith("r")
    assert route_id("GET", "/days/{day}") == route_id("GET", "/days/{date}")
    assert route_id("GET", "/days/{day}") != route_id("POST", "/days/{day}")


def test_callable_objects_with_async_call_are_accepted():
    pending = builder(["exporters"])
    pending.context.exporters.add("json", AsyncCallable())
    assert pending.seal().descriptors[0].registration.local_id == "json"


@pytest.mark.parametrize(
    ("cron", "code"),
    [
        ([("minute", "1")], "registration_schedule"),
        ({}, "registration_schedule"),
        ({"second": "1"}, "registration_schedule"),
        ({"minute": ""}, "registration_text"),
        ({"minute": 5}, "registration_text"),
        ({"minute": "99"}, "registration_schedule"),
    ],
    ids=["not-mapping", "empty", "unknown-field", "empty-text", "not-text", "out-of-range"],
)
def test_cron_schedules_are_validated_before_registration(cron, code):
    pending = builder(["jobs"])
    with pytest.raises(PluginValidationError, match=f"^{code}$"):
        pending.context.jobs.add("refresh", callback, cron=cron)


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"interval_seconds": 60, "max_instances": 0}, "registration_limit"),
        ({"interval_seconds": 60, "timeout_seconds": True}, "registration_limit"),
        ({"interval_seconds": 60, "coalesce": 1}, "registration_schedule"),
        ({}, "registration_schedule"),
    ],
)
def test_job_limits_and_flags_are_typed(options, code):
    pending = builder(["jobs"])
    with pytest.raises(PluginValidationError, match=f"^{code}$"):
        pending.context.jobs.add("refresh", callback, **options)


def test_route_query_fields_must_be_a_schema_mapping():
    pending = builder(["routes"])
    with pytest.raises(PluginValidationError, match="^registration_query_fields$"):
        pending.context.routes.add("GET", "/status", callback, query_fields=["day"])
    pending.context.routes.add(
        "GET",
        "/status",
        callback,
        query_fields={"day": {"type": "string", "maxLength": 10, "x-labels": LABEL}},
    )
    [entry] = pending.seal().descriptors
    assert entry.options["query_fields"]["day"]["type"] == "string"


@pytest.mark.parametrize(
    ("media_types", "code"),
    [
        ("text/xml", "registration_sequence"),
        ([], "registration_sequence"),
        (["text/xml", "text/xml"], "registration_duplicate_value"),
        (["not a media type"], "registration_media_type"),
        ([""], "registration_text"),
    ],
)
def test_import_media_types_are_distinct_valid_names(media_types, code):
    pending = builder(["imports"])
    with pytest.raises(PluginValidationError, match=f"^{code}$"):
        pending.context.imports.add(
            "file",
            callback,
            media_types=media_types,
            max_upload_bytes=1024,
            max_uncompressed_bytes=4096,
        )


def test_event_subscriptions_accept_only_sync_completion():
    pending = builder(["jobs"])
    with pytest.raises(PluginValidationError, match="^registration_event$"):
        pending.context.events.subscribe("sync.started", callback)


def test_metric_units_must_be_text():
    pending = builder(["metrics"])
    with pytest.raises(PluginValidationError, match="^registration_text$"):
        pending.context.metrics.add("score", callback, method_version="test/1", unit="")


def test_umay_tools_require_an_input_schema():
    pending = builder(["umay_tools"])
    with pytest.raises(PluginValidationError, match="^registration_input_schema$"):
        pending.context.umay.add("explain", callback, description=LABEL, input_schema=None)


def test_local_ids_must_be_text():
    pending = builder(["exporters"])
    with pytest.raises(PluginValidationError, match="^invalid_local_id$"):
        pending.context.exporters.add(7, callback)


def test_builder_enforces_its_registration_limit():
    pending = builder(["exporters"], registration_limit=1)
    pending.context.exporters.add("first", callback)
    with pytest.raises(PluginValidationError, match="^registration_limit$"):
        pending.context.exporters.add("second", callback)


def test_worker_bindings_keep_only_this_plugins_aliases():
    from app.core.plugin_types import LegacySourceBinding

    own = LegacySourceBinding("example.daily", "OWN", "own:", "OWN_SOURCE")
    other = LegacySourceBinding("example.other", "OTHER", "other:", "OTHER_SOURCE")
    pending = builder(["sources"], legacy_bindings={"own": own, "other": other})
    assert pending.worker_bindings() == {"own": own}


def descriptors():
    pending = builder(["routes", "exporters", "sources"])
    pending.context.routes.add("GET", "/status/{day}", callback)
    pending.context.exporters.add("json", callback)
    pending.context.readers.add(
        "daily", label=LABEL, source_code=pending.context.plugin_id, daily=callback
    )
    return worker_descriptors(pending.seal())


def proxy(address):
    async def forwarded(*args):
        return address

    return forwarded


def test_worker_descriptors_round_trip_through_callback_proxies():
    described, callbacks = descriptors()
    assert sorted(address.id for address in callbacks) == list(range(1, len(callbacks) + 1))
    restored = restore_descriptors(builder(["routes", "exporters", "sources"]), described, proxy)
    assert [entry.interface for entry in restored.descriptors] == [
        "routes",
        "exporters",
        "readers",
    ]


@pytest.mark.parametrize(
    "damage",
    [
        lambda items: items.__setitem__(0, "not-a-dict"),
        lambda items: items[0].pop("opts"),
        lambda items: items[0].__setitem__("interface", "unknown"),
        lambda items: items[0].__setitem__("local_id", 7),
        lambda items: items[0]["opts"].__setitem__("extra", 1),
        lambda items: items[0]["callbacks"].__setitem__("unexpected", 1),
        lambda items: items[0].__setitem__("local_id", "r" + "0" * 20),
        lambda items: items[1]["callbacks"].__setitem__("callback", 0),
        lambda items: items[1]["callbacks"].__setitem__("callback", 1),
    ],
    ids=[
        "item-type",
        "missing-key",
        "interface",
        "local-id-type",
        "extra-option",
        "extra-callback",
        "route-identity",
        "callback-zero",
        "callback-reused",
    ],
)
def test_restored_descriptors_must_match_registration_signatures(damage):
    described, _ = descriptors()
    damage(described)
    with pytest.raises(PluginValidationError, match="^invalid_registration_descriptor$"):
        restore_descriptors(builder(["routes", "exporters", "sources"]), described, proxy)


def test_restored_descriptor_count_is_bounded():
    with pytest.raises(PluginValidationError, match="^registration_limit$"):
        restore_descriptors(builder(["routes"]), {"interface": "routes"}, proxy)
    with pytest.raises(PluginValidationError, match="^registration_limit$"):
        restore_descriptors(builder(["routes"]), [{}] * 513, proxy)


def test_dispatching_registry_refuses_in_process_registrations():
    pending = builder(["exporters"])
    pending.context.exporters.add("json", callback)
    sealed = pending.seal()
    registry = PluginRegistry(require_dispatch=True)
    with pytest.raises(PluginValidationError, match="^worker_dispatch_required$"):
        registry.publish(sealed)
    assert registry.snapshot() == {}
    PluginRegistry().publish(sealed)


def test_schema_input_is_validated_for_routes():
    pending = builder(["routes"])
    with pytest.raises(PluginValidationError):
        pending.context.routes.add(
            "POST", "/run", callback, input_schema={**SCHEMA, "type": "array"}
        )
