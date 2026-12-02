"""Private SDK setup and atomic publication of immutable activation descriptors."""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from threading import Lock
from types import MappingProxyType
from typing import Any, cast

from apscheduler.triggers.cron import CronTrigger

from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import Dispatch
from app.core.plugin_manifest import schema_document, validate_settings_schema
from app.core.plugin_paths import tool_name
from app.core.plugin_sdk_schema import READER_REGISTRATION_OPTIONAL
from app.core.plugin_sdk_values import daily_reader_metrics
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    Budgets,
    ExtensionKind,
    JsonValue,
    LegacySourceBinding,
    Manifest,
    PluginId,
    WebhookRegistration,
)
from app.core.plugin_validation import bounded_value, fail, json_equal, validate_schema
from app.core.plugin_wire import Json, Payload, is_integer
from app.core.plugin_wire_values import WireError


def frozen(value: Any) -> Any:
    """Copy descriptor containers, retaining the identity of registered callables."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: frozen(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(frozen(item) for item in value)
    return value


@dataclass(frozen=True)
class RegisteredDescriptor:
    interface: str
    registration: sdk.Registration
    options: Mapping[str, Any]
    binding: LegacySourceBinding | None = None


@dataclass(frozen=True)
class PluginRegistrations:
    plugin_id: str
    version: str
    descriptors: tuple[RegisteredDescriptor, ...]
    receivers: tuple[Mapping[str, Any], ...]
    frontend: Mapping[str, Any] | None
    dispatch: Dispatch | None = None
    archive_sha256: str | None = None


@dataclass(frozen=True)
class DeclaredSecrets:
    names: frozenset[str]

    def declared(self, name: str) -> bool:
        return name in self.names


@dataclass(frozen=True)
class SetupContext:
    plugin_id: PluginId
    settings: Mapping[str, JsonValue]
    budgets: Budgets
    secrets: sdk.SecretDescriptors
    resources: sdk.Resources
    work: sdk.ManagedWork
    routes: sdk.Routes
    sources: sdk.Sources
    normalizers: sdk.Normalizers
    readers: sdk.Readers
    jobs: sdk.JobRegistrations
    events: sdk.Events
    imports: sdk.Imports
    webhooks: sdk.Webhooks
    exporters: sdk.Exporters
    senders: sdk.Senders
    metrics: sdk.MetricRegistrations
    umay: sdk.UmayTools


# Use the shipped SDK's exact positional/keyword/default contract at the setup boundary.
INTERFACES = {
    "routes": sdk.Routes.add,
    "sources": sdk.Sources.add,
    "normalizers": sdk.Normalizers.add,
    "readers": sdk.Readers.add,
    "jobs": sdk.JobRegistrations.add,
    "events": sdk.Events.subscribe,
    "imports": sdk.Imports.add,
    "webhooks": sdk.Webhooks.add,
    "exporters": sdk.Exporters.add,
    "senders": sdk.Senders.add,
    "metrics": sdk.MetricRegistrations.add,
    "umay": sdk.UmayTools.add,
}
KINDS = {"readers": "sources", "normalizers": "sources", "events": "jobs", "umay": "umay_tools"}
READER_CALLBACKS = ("daily", "heart_rate", "workouts", "archive_bounds", "devices", "availability")
POLICIES = ("merge_devices", "duplicate_policy", "source_match")
MAX_WORKER_REGISTRATIONS = 512


@dataclass(frozen=True)
class Add:
    add: Callable[..., None]


@dataclass(frozen=True)
class Subscribe:
    subscribe: Callable[..., None]


def positive(value: object, minimum: int = 1) -> None:
    if type(value) is not int or value < minimum:
        fail("registration_limit")


def text_value(value: object) -> None:
    if not isinstance(value, str) or not value:
        fail("registration_text")
    bounded_value(value, postgres=True)


def strings(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value:
        fail("registration_sequence")
    for item in value:
        text_value(item)
    result = tuple(value)
    if len(set(result)) != len(result):
        fail("registration_duplicate_value")
    return result


def async_callback(callback: object) -> sdk.Callback:
    if not inspect.iscoroutinefunction(callback) and not (
        callable(callback) and inspect.iscoroutinefunction(type(callback).__call__)
    ):
        fail("registration_async_callback")
    return cast(sdk.Callback, callback)


def select_callback(interface: str, options: dict[str, Any]) -> sdk.Callback:
    if interface == "sources":
        return async_callback(options.pop("pull"))
    if interface != "readers":
        return async_callback(options.pop("callback"))
    supplied = [options[name] for name in READER_CALLBACKS if options[name] is not None]
    if not supplied:
        fail("missing_reader_callback")
    for callback in supplied:
        async_callback(callback)
    for key in POLICIES:
        policy = options[key]
        if policy is not None and (
            not callable(policy)
            or inspect.iscoroutinefunction(policy)
            or inspect.iscoroutinefunction(type(policy).__call__)
        ):
            fail("registration_sync_policy")
    return supplied[0]


def route_id(method: str, path: str) -> str:
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or any(c in path for c in ("?", "#", "\\", "%"))
    ):
        fail("registration_route")
    components = path[1:].split("/") if path != "/" else []
    params: set[str] = set()
    structure: list[str] = []
    for part in components:
        parameter = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z_0-9]*)\}", part)
        if parameter:
            if parameter[1] in params:
                fail("registration_route")
            params.add(parameter[1])
            structure.append("{}")
        elif re.fullmatch(r"[A-Za-z0-9_~.-]+", part) and part not in {".", ".."}:
            structure.append(part)
        else:
            fail("registration_route")
    # A stable local ID for the SDK uniqueness/length checks; dispatch uses the
    # method and original path. Parameter renamings denote the same route.
    digest = hashlib.sha256((method + "/" + "/".join(structure)).encode()).hexdigest()
    return "r" + digest[:20]


def input_schema(schema: object) -> None:
    doc = schema_document("manifest")
    bounded_value(schema)
    validate_schema(schema, doc["properties"]["settings_schema"], doc)
    validate_settings_schema(cast(dict, schema))


def check_job(options: dict[str, Any], budgets: Budgets) -> None:
    interval, cron = options["interval_seconds"], options["cron"]
    if (interval is None) == (cron is None):
        fail("registration_schedule")
    if interval is not None:
        positive(interval, budgets.min_job_interval_seconds)
    else:
        if (
            not isinstance(cron, Mapping)
            or not cron
            or cron.keys() - {"minute", "hour", "day_of_week"}
        ):
            fail("registration_schedule")
        for expression in cron.values():
            text_value(expression)
        try:
            CronTrigger(**cron, timezone="UTC")
        except (ValueError, TypeError):
            fail("registration_schedule")
    for key in ("max_instances", "misfire_grace_seconds", "timeout_seconds"):
        positive(options[key])
    if type(options["coalesce"]) is not bool:
        fail("registration_schedule")


def normalize_daily_metrics(options: dict[str, Any]) -> None:
    metrics = options.pop("daily_metrics", None)
    if metrics is None:
        return
    if options["daily"] is None:
        fail("invalid_daily_metrics")
    try:
        options["daily_metrics"] = daily_reader_metrics(metrics)
    except WireError:
        fail("invalid_daily_metrics")


def validate_options(interface: str, options: dict[str, Any], budgets: Budgets) -> None:
    label = {"umay": "description", "sources": "label", "readers": "label"}.get(interface)
    if label:
        localized = options[label]
        bounded_value(localized)
        validate_schema(localized, schema_document("manifest")["$defs"]["localized"])
    if options.get("input_schema") is not None:
        input_schema(options["input_schema"])
    if interface == "jobs":
        check_job(options, budgets)
    elif interface == "routes":
        positive(options["max_body_bytes"])
        fields = options["query_fields"]
        if fields is not None:
            if not isinstance(fields, dict):
                fail("registration_query_fields")
            input_schema({"type": "object", "properties": fields, "additionalProperties": False})
    elif interface == "imports":
        positive(options["max_upload_bytes"])
        positive(options["max_uncompressed_bytes"])
        options["media_types"] = strings(options["media_types"])
        for media in options["media_types"]:
            if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", media):
                fail("registration_media_type")
    elif interface == "senders":
        options["hosts"] = strings(options["hosts"])
    elif interface == "events" and options["event"] != "sync.completed":
        fail("registration_event")
    elif interface == "metrics":
        text_value(options["unit"])
        text_value(options["method_version"])
    elif interface == "umay" and options["input_schema"] is None:
        fail("registration_input_schema")


class RegistrationBuilder:
    def __init__(
        self,
        manifest: Manifest,
        *,
        settings: Mapping[str, JsonValue],
        resources: sdk.Resources,
        work: sdk.ManagedWork,
        budgets: Budgets = DEFAULT_BUDGETS,
        legacy_bindings: Mapping[str, LegacySourceBinding] | None = None,
        receiver_owners: Mapping[str, str] | None = None,
        registration_limit: int | None = None,
    ):
        self._manifest = deepcopy(manifest)
        self._bindings = dict(legacy_bindings or {})
        self._owners = dict(receiver_owners or {})
        self._budgets = budgets
        self._registration_limit = registration_limit
        self._entries: list[RegisteredDescriptor] = []
        self._closed = False
        self._lock = Lock()
        ports = {
            interface: (Subscribe if interface == "events" else Add)(self._port(interface, method))
            for interface, method in INTERFACES.items()
        }
        self.context = cast(
            sdk.PluginContext,
            SetupContext(
                plugin_id=PluginId(manifest["id"]),
                settings=frozen(settings),
                budgets=budgets,
                secrets=DeclaredSecrets(frozenset(d["name"] for d in manifest.get("secrets", []))),
                resources=resources,
                work=work,
                **cast(dict[str, Any], ports),
            ),
        )

    def matches_manifest(self, manifest: Manifest) -> bool:
        return json_equal(self._manifest, manifest)

    def _port(self, interface: str, method: Callable) -> Callable:
        signature = inspect.signature(method)

        def register(*args: Any, **kwargs: Any) -> None:
            if self._closed:
                fail("registration_closed")
            bound = signature.bind(None, *args, **kwargs)
            bound.apply_defaults()
            options = dict(bound.arguments)
            del options["self"]
            self._register(interface, options)

        return register

    def _register(self, interface: str, options: dict[str, Any]) -> None:
        kind = cast(ExtensionKind, KINDS.get(interface, interface))
        if kind not in self._manifest["extensions"]:
            fail("undeclared_registration")
        if interface == "readers":
            normalize_daily_metrics(options)
        callback = select_callback(interface, options)
        validate_options(interface, options, self._budgets)
        effect = sdk.registration_effect(
            kind, effect=options.get("effect", "read"), method=options.get("method")
        )
        if interface == "routes":
            local_id = route_id(options["method"], options["path"])
        elif interface == "events":
            local_id = "sync-completed"
        else:
            local_id = options.pop("local_id")
            if not isinstance(local_id, str):
                fail("invalid_local_id")
        webhook = WebhookRegistration(**options) if interface == "webhooks" else None
        registration = sdk.Registration(
            kind,
            local_id,
            callback,
            effect=effect,
            method=options.get("method"),
            hosts=options.get("hosts"),
            source_code=options.get("source_code"),
            legacy_alias=options.get("legacy_alias"),
            webhook=webhook,
        )
        binding = (
            sdk.resolve_source_binding(
                self._manifest["id"], registration.legacy_alias, self._bindings
            )
            if kind == "sources"
            else None
        )
        entry = RegisteredDescriptor(interface, registration, frozen(options), binding)
        with self._lock:
            if self._closed:
                fail("registration_closed")
            if (
                self._registration_limit is not None
                and len(self._entries) >= self._registration_limit
            ):
                fail("registration_limit")
            self._entries.append(entry)

    def seal(self) -> PluginRegistrations:
        with self._lock:
            if self._closed:
                fail("registration_closed")
            self._closed = True
            entries = tuple(self._entries)
        sdk.validate_registrations(
            self._manifest,
            [d.registration for d in entries],
            legacy_bindings=self._bindings,
            receiver_owners=self._owners,
        )
        return PluginRegistrations(
            self._manifest["id"],
            self._manifest["version"],
            entries,
            frozen(self._manifest.get("public_receivers", [])),
            frozen(self._manifest.get("frontend")),
        )

    def worker_bindings(self) -> dict[str, LegacySourceBinding]:
        """Provide only this manifest's legacy bindings to its setup builder."""
        return {
            alias: binding
            for alias, binding in self._bindings.items()
            if binding.plugin_id == self._manifest["id"]
        }


@dataclass(frozen=True)
class CallbackAddress:
    interface: str
    slot: str
    id: int
    owner: object | None = field(default=None, repr=False)


def callback_slots(interface: str) -> tuple[str, ...]:
    if interface == "readers":
        return READER_CALLBACKS + POLICIES
    return ("pull",) if interface == "sources" else ("callback",)


def descriptor_value(value: Any) -> Json:
    if type(value) in (dict, MappingProxyType):
        return {key: descriptor_value(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [descriptor_value(item) for item in value]
    return value


def worker_descriptors(
    registrations: PluginRegistrations,
) -> tuple[list[Json], dict[CallbackAddress, Callable]]:
    descriptions: list[Json] = []
    callbacks: dict[CallbackAddress, Callable] = {}
    for entry in registrations.descriptors:
        slots = callback_slots(entry.interface)
        opts = {
            key: descriptor_value(value) for key, value in entry.options.items() if key not in slots
        }
        registered: Payload = {}
        for slot in slots:
            callback = (
                entry.options[slot] if entry.interface == "readers" else entry.registration.callback
            )
            if callback is not None:
                ident = len(callbacks) + 1
                callbacks[CallbackAddress(entry.interface, slot, ident)] = callback
                registered[slot] = ident
        descriptions.append(
            dict(
                interface=entry.interface,
                local_id=entry.registration.local_id,
                opts=opts,
                callbacks=registered,
            )
        )
    return descriptions, callbacks


def restore_descriptors(
    builder: RegistrationBuilder, descriptions: Json, proxy: Callable[[CallbackAddress], Callable]
) -> PluginRegistrations:
    if not isinstance(descriptions, list) or len(descriptions) > MAX_WORKER_REGISTRATIONS:
        fail("registration_limit")
    used: set[int] = set()
    for item in descriptions:
        _restore_descriptor(builder, item, used, proxy)
    return builder.seal()


def _restore_descriptor(
    builder: RegistrationBuilder,
    item: Json,
    used: set[int],
    proxy: Callable[[CallbackAddress], Callable],
) -> None:
    if not isinstance(item, dict) or item.keys() != {"interface", "local_id", "opts", "callbacks"}:
        fail("invalid_registration_descriptor")
    interface, local_id, opts, callbacks = (
        item["interface"],
        item["local_id"],
        item["opts"],
        item["callbacks"],
    )
    if (
        not isinstance(interface, str)
        or interface not in INTERFACES
        or not isinstance(local_id, str)
        or not isinstance(opts, dict)
        or not isinstance(callbacks, dict)
    ):
        fail("invalid_registration_descriptor")
    slots = callback_slots(interface)
    parameters = inspect.signature(INTERFACES[interface]).parameters
    optional = set(READER_REGISTRATION_OPTIONAL) if interface == "readers" else set()
    expected = parameters.keys() - {"self", "local_id", *slots, *optional}
    if opts.keys() - optional != expected or callbacks.keys() - set(slots):
        fail("invalid_registration_descriptor")
    options: dict[str, Any] = dict(opts)
    if "local_id" in parameters:
        options["local_id"] = local_id
    elif local_id != (
        route_id(options["method"], options["path"]) if interface == "routes" else "sync-completed"
    ):
        fail("invalid_registration_descriptor")
    for slot in slots:
        if slot not in callbacks:
            options[slot] = None
            continue
        ident = callbacks[slot]
        if not is_integer(ident, 1) or ident in used:
            fail("invalid_registration_descriptor")
        key = cast(int, ident)
        used.add(key)
        options[slot] = proxy(CallbackAddress(interface, slot, key))
    builder._register(interface, options)


def published_names(candidate: PluginRegistrations) -> set[tuple[str, str]]:
    names = {("receiver", receiver["path"]) for receiver in candidate.receivers}
    for item in candidate.descriptors:
        if item.interface == "umay":
            names.add(("tool", tool_name(candidate.plugin_id, item.registration.local_id)))
        if item.binding is not None:
            names.update(
                (("source", item.binding.source_code), ("provider", item.binding.provider))
            )
    return names


class PluginRegistry:
    """Lifecycle admission serializes readiness with publication. Reads need no await."""

    def __init__(self, *, require_dispatch: bool = False):
        self._require_dispatch = require_dispatch
        self._published: Mapping[str, PluginRegistrations] = MappingProxyType({})
        self._lock = Lock()

    def snapshot(self) -> Mapping[str, PluginRegistrations]:
        return self._published

    def _check(self, candidate: PluginRegistrations) -> None:
        names = published_names(candidate)
        for plugin_id, installed in self._published.items():
            if plugin_id != candidate.plugin_id and names & published_names(installed):
                fail("registration_collision")

    def preflight(self, candidate: PluginRegistrations) -> None:
        with self._lock:
            self._check(candidate)

    def publish(self, candidate: PluginRegistrations) -> None:
        if self._require_dispatch and candidate.dispatch is None:
            fail("worker_dispatch_required")
        with self._lock:
            self._check(candidate)
            self._published = MappingProxyType({**self._published, candidate.plugin_id: candidate})

    def withdraw(self, plugin_id: str) -> PluginRegistrations | None:
        with self._lock:
            prior = self._published.get(plugin_id)
            if prior is not None:
                self._published = MappingProxyType(
                    {k: v for k, v in self._published.items() if k != plugin_id}
                )
            return prior

    def clear(self) -> None:
        with self._lock:
            self._published = MappingProxyType({})
