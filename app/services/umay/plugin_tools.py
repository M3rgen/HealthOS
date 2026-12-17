"""Immutable thread tool definitions and checked dispatch of active Umay registrations."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from app.core.plugin_dispatch_port import dispatch_for
from app.core.plugin_manifest import validate_settings
from app.core.plugin_paths import tool_name
from app.core.plugin_result_evidence import (
    evidence_refusal,
    holds_issued_evidence,
    issued_evidence,
)
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_validation import bounded_value
from app.services import operations

from .plugin_capabilities import check_catalog
from .plugin_transfer import Binding, ToolGrants, ToolRefused, wire

if TYPE_CHECKING:
    from app.services.operations.plugin_registry import (
        PluginRegistrations,
        PluginRegistry,
        RegisteredDescriptor,
    )
    from app.services.synchronization.plugin_runtime import CallbackAdmission


logger = logging.getLogger(__name__)

# Round 3, B1: a read tool's result that echoes evidence the host issued to that same call is
# refused with a fixed, value-free reply. The rule and the refusal live in the plugin contract
# layer (``app.core.plugin_result_evidence``) so the plugin test kit applies the same ones.


class ResultHoldsEvidence(Exception):
    """Carries nothing: the refusal and its log line are fixed."""


def plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(x) for x in value]
    return value


def unique_json(pairs: list[tuple[str, object]]) -> dict:
    out = {}
    for k, v in pairs:
        if k in out:
            raise ToolRefused("invalid_arguments")
        out[k] = v
    return out


type SourceCheck = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class ToolInvocation:
    """Authority and reply channel of the browser turn requesting this tool."""

    thread: str
    session: str
    authorized: Callable[[], bool]
    grants: ToolGrants
    notify: Callable[[dict], Awaitable[None]]
    watch_source: Callable[[SourceCheck], None] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class ToolEntry:
    owner: PluginRegistrations
    descriptor: RegisteredDescriptor


@dataclass(frozen=True)
class ToolCatalog:
    encoded: bytes
    entries: Mapping[str, ToolEntry]
    owners: Mapping[str, PluginRegistrations]

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.encoded).hexdigest()

    def document(self) -> dict:
        return json.loads(self.encoded)


class Runtime(Protocol):
    def admit(
        self,
        plugin_id: str,
        *,
        expected: PluginRegistrations,
        timeout_seconds: float | None = None,
    ) -> AbstractAsyncContextManager[CallbackAdmission]: ...


class ToolScope(Protocol):
    def __call__(
        self,
        entry: ToolEntry,
        destination: str,
        arguments: Mapping,
        authorized: Callable[[], bool],
        *,
        watch_source: Callable[[SourceCheck], None] | None = None,
    ) -> AbstractAsyncContextManager[Any]: ...


class PluginTools:
    def __init__(
        self,
        registry: PluginRegistry,
        runtime: Runtime,
        context_factory: Callable[[PluginRegistrations, RegisteredDescriptor, str], Any],
        destination_resolver: Callable[
            [PluginRegistrations, RegisteredDescriptor], Sequence[str] | str
        ],
    ):
        self.scoped_context: ToolScope | None = None
        self.registry, self.runtime = registry, runtime
        self.context_factory, self.destination_resolver = context_factory, destination_resolver

    def snapshot(self) -> ToolCatalog:
        owners = self.registry.snapshot()
        entries: dict[str, ToolEntry] = {}
        tools, sources = [], set()
        for owner in sorted(owners.values(), key=lambda x: x.plugin_id):
            for item in owner.descriptors:
                if item.interface in {"sources", "readers"} and item.binding is not None:
                    sources.add("projection")
                if item.interface != "umay":
                    continue
                name = tool_name(owner.plugin_id, item.registration.local_id)
                if name in entries or len(entries) >= 128:
                    raise ToolRefused("tool_catalog_invalid")
                entries[name] = ToolEntry(owner, item)
                tools.append(
                    {
                        "name": name,
                        "description": item.options["description"]["en"],
                        "inputSchema": plain(item.options["input_schema"]),
                        "effect": item.registration.effect,
                    }
                )
        document = {
            "owners": [[k, v.version] for k, v in sorted(owners.items())],
            "tools": sorted(tools, key=lambda x: x["name"]),
            "sources": sorted(sources),
        }
        encoded = wire(check_catalog(document))
        if len(encoded) > DEFAULT_BUDGETS.metadata_bytes:
            raise ToolRefused("tool_catalog_invalid")
        return ToolCatalog(encoded, MappingProxyType(entries), owners)

    def current(self, catalog: ToolCatalog) -> bool:
        return self.registry.snapshot() is catalog.owners

    async def dispatch(
        self,
        catalog: ToolCatalog,
        name: str,
        raw: object,
        call: ToolInvocation,
    ) -> tuple[object, bool]:
        try:
            if not self.current(catalog) or name not in catalog.entries or not call.authorized():
                raise ToolRefused("tool_catalog_stale")
            entry = catalog.entries[name]
            if isinstance(raw, str):
                if len(raw.encode()) > DEFAULT_BUDGETS.json_input_bytes:
                    raise ToolRefused("invalid_arguments")
                raw = json.loads(raw, object_pairs_hook=unique_json)
            bounded_value(raw, postgres=True)
            if not isinstance(raw, dict) or len(wire(raw)) > DEFAULT_BUDGETS.json_input_bytes:
                raise ToolRefused("invalid_arguments")
            args = validate_settings(
                plain(entry.descriptor.options["input_schema"]), json.loads(wire(raw))
            )
            destination = ""
            if entry.descriptor.registration.effect == "write":
                async with self.runtime.admit(
                    entry.owner.plugin_id,
                    expected=entry.owner,
                    timeout_seconds=DEFAULT_BUDGETS.grant_seconds,
                ):
                    destination = await self._approve(catalog, name, args, entry, call)
            if not self.current(catalog) or not call.authorized():
                raise ToolRefused("tool_catalog_stale")

            def authorized() -> bool:
                return self.current(catalog) and call.authorized()

            scope = (
                self.scoped_context(
                    entry, destination, args, authorized, watch_source=call.watch_source
                )
                if self.scoped_context is not None
                else nullcontext(self.context_factory(entry.owner, entry.descriptor, destination))
            )
            admit = self.runtime.admit(entry.owner.plugin_id, expected=entry.owner)
            async with AsyncExitStack() as stack:
                # Bind read ports inside the callback deadline and published release.
                if (
                    self.scoped_context is not None
                    and entry.descriptor.registration.effect == "read"
                ):
                    admission = await stack.enter_async_context(admit)
                    context = await stack.enter_async_context(scope)
                else:
                    context = await stack.enter_async_context(scope)
                    admission = await stack.enter_async_context(admit)
                issued = issued_evidence(context)
                result = await dispatch_for(admission.published).umay(
                    entry.descriptor.registration.callback,
                    context,
                    args,
                    deadline=admission.deadline,
                )
            if not self.current(catalog) or not call.authorized():
                raise ToolRefused("tool_catalog_stale")
            bounded_value(result, postgres=True)
            output = wire(result)
            if len(output) > DEFAULT_BUDGETS.json_output_bytes:
                raise ToolRefused("tool_output_limit")
            if holds_issued_evidence(issued, output):
                raise ResultHoldsEvidence
            return json.loads(output), True
        except ResultHoldsEvidence:
            logger.warning(
                "Umay plugin tool result refused: it held archive evidence issued to the call (%s)",
                name,
            )
            return evidence_refusal(), False
        except operations.plugin_process_watch.OutcomeUnknown:
            return {"error": "outcome_unknown"}, False
        except (
            operations.plugin_process_watch.WorkerCapacity,
            operations.plugin_process_watch.WorkerUnavailable,
        ):
            return {"error": "plugin_tool_unavailable"}, False
        except Exception:
            return {"error": "plugin_tool_refused"}, False

    async def _approve(
        self,
        catalog: ToolCatalog,
        name: str,
        args: dict,
        entry: ToolEntry,
        call: ToolInvocation,
    ) -> str:
        def binding() -> Binding:
            configured = self.destination_resolver(entry.owner, entry.descriptor)
            targets = (configured,) if isinstance(configured, str) else configured
            if (
                not targets
                or len(targets) > 128
                or any(
                    not isinstance(value, str) or not value or len(value.encode()) > 1024
                    for value in targets
                )
            ):
                raise ToolRefused("destination_unavailable")
            destination = args.get("destination", targets[0] if len(targets) == 1 else None)
            if not isinstance(destination, str) or destination not in targets:
                raise ToolRefused("destination_unavailable")
            return Binding.for_call(
                call.session, call.thread, catalog.digest, name, args, destination
            )

        initial = binding()
        operation, event = call.grants.propose(
            initial, current=lambda: self.current(catalog) and call.authorized()
        )
        try:
            async with asyncio.timeout(DEFAULT_BUDGETS.grant_seconds):
                await call.notify(
                    {
                        "type": "plugin_confirmation",
                        "operation_id": operation,
                        "tool": name,
                        "arguments": json.loads(wire(args)),
                        "destination": initial.destination,
                        "expires_in": DEFAULT_BUDGETS.grant_seconds,
                    }
                )
                await event.wait()
            call.grants.consume(
                operation, binding(), lambda: self.current(catalog) and call.authorized()
            )
            return initial.destination
        finally:
            call.grants.discard(operation)


@dataclass(frozen=True)
class PluginThread:
    service: PluginTools
    catalog: ToolCatalog
    grants: ToolGrants
    session: str
    authorized: Callable[[], bool]

    def current(self) -> bool:
        return self.service.current(self.catalog) and self.authorized()
