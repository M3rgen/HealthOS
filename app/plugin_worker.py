"""Fixed child entry point for verified API-1 plugins."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from enum import Enum, auto
from types import MappingProxyType
from typing import cast

from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_validation import PluginValidationError
from app.core.plugin_wire import Kind, ReplyCode, encode_frame, is_integer
from app.core.plugin_wire_values import WireError
from app.plugin_sdk_remote import RemoteWork, remote_call
from app.plugin_sdk_remote_transport import Remote
from app.plugin_worker_calls import dispatch, error
from app.plugin_worker_context import WorkerResources, WorkerWork
from app.services.operations.plugin_development_tree import checkout_tree
from app.services.operations.plugin_loader import (
    LifecycleHooks,
    PluginLoadError,
    private_entry,
    setup_plugin,
    verify,
)
from app.services.operations.plugin_process import WorkerIdentity, worker_main
from app.services.operations.plugin_process_watch import RequestScope, Response
from app.services.operations.plugin_registry import (
    MAX_WORKER_REGISTRATIONS,
    POLICIES,
    CallbackAddress,
    RegistrationBuilder,
    worker_descriptors,
)
from app.services.operations.plugin_worker_loader import (
    MAX_METADATA,
    metadata_bytes,
    pull_candidate,
    registration_chunk,
)

type CallFactory = Callable[[RequestScope, Mapping[str, object]], object]


class Phase(Enum):
    NEW = auto()
    LOADING = auto()
    REGISTERED = auto()
    STARTING = auto()
    ACTIVE = auto()
    FAILED = auto()
    STOPPING = auto()
    STOPPED = auto()


def _ok() -> Response:
    return Response(Kind.OK, {"value": None})


class WorkerRuntime:
    def __init__(
        self, identity: WorkerIdentity, call_factory: CallFactory | None, *, use_sdk: bool = False
    ) -> None:
        self._identity = identity
        self._call_factory = call_factory
        self._use_sdk = use_sdk
        self._phase = Phase.NEW
        self._code = ExitStack()
        self._resources = WorkerResources()
        self._work = WorkerWork()
        self._hooks: LifecycleHooks | None = None
        self._start_attempted = False
        self._stop_error: ReplyCode | None = None
        self._callbacks: Mapping[CallbackAddress, Callable] = {}
        self._descriptions = b""
        self._registration_offset = 0
        self._active_calls = 0

    async def __call__(self, scope: RequestScope) -> Response:
        match scope.frame.kind:
            case Kind.LOAD:
                return await self._load(scope)
            case Kind.START:
                return await self._start(scope)
            case Kind.STOP:
                return await self._stop(scope)
            case Kind.CALL:
                return await self._call(scope)
            case _:
                return error(ReplyCode.INVALID_WORKER_STATE)

    async def _load(self, scope: RequestScope) -> Response:
        offset = scope.frame.payload["offset"]
        length = scope.frame.payload.get("length")
        if not is_integer(offset, 0, MAX_METADATA):
            raise WireError()
        if "length" not in scope.frame.payload:
            if (
                self._phase != Phase.REGISTERED
                or offset != self._registration_offset
                or not self._descriptions
            ):
                return error(ReplyCode.INVALID_WORKER_STATE)
            return self._registered(cast(int, offset))
        if self._phase != Phase.NEW:
            return error(ReplyCode.INVALID_WORKER_STATE)
        if offset != 0 or not is_integer(length, 1, MAX_METADATA):
            raise WireError()
        self._phase = Phase.LOADING
        if self._use_sdk:
            self._work.track_tasks()
        try:
            return await self._verify_and_load(scope, cast(int, length))
        finally:
            if self._phase is Phase.LOADING:
                self._phase = Phase.FAILED

    async def _verify_and_load(self, scope: RequestScope, length: int) -> Response:
        try:
            candidate = await pull_candidate(scope, length)
            candidate.check(self._identity)
            if candidate.development:
                actual, tree, inventory = checkout_tree(
                    candidate.root, self._identity.build, self._code
                )
                if actual != candidate.record:
                    raise PluginLoadError("candidate_invalidated")
                modules, entry, attribute = private_entry(
                    candidate.root, tree, inventory, actual.manifest
                )
            else:
                modules, entry, attribute = verify(
                    candidate.root,
                    candidate.helper_uid,
                    self._identity.build,
                    candidate.record,
                    self._code,
                )
        except (OSError, ValueError, TypeError, ImportError, KeyError):
            return error(ReplyCode.CANDIDATE_INVALIDATED)

        builder = RegistrationBuilder(
            candidate.record.manifest,
            settings=candidate.settings,
            resources=self._resources,
            work=self._work,
            budgets=candidate.budgets,
            legacy_bindings=candidate.bindings,
            registration_limit=MAX_WORKER_REGISTRATIONS,
        )
        modules.install(self._code)
        try:
            # Import and setup execute arbitrary author code. Never propagate its exception.
            self._hooks = setup_plugin(modules, entry, attribute, builder)
        except MemoryError:
            raise
        except Exception:
            return error(ReplyCode.SETUP_FAILED)
        try:
            sealed = builder.seal()
        except (PluginValidationError, TypeError):
            return error(ReplyCode.SETUP_FAILED)
        descriptions, callbacks = worker_descriptors(sealed)
        try:
            self._descriptions = metadata_bytes(descriptions)
        except ValueError:
            return error(ReplyCode.REGISTRATION_LIMIT)
        self._callbacks = MappingProxyType(callbacks)
        self._phase = Phase.REGISTERED
        return self._registered(0)

    def _registered(self, offset: int) -> Response:
        result = registration_chunk(self._descriptions, offset)
        self._registration_offset += cast(int, result["raw_len"])
        if self._registration_offset == len(self._descriptions):
            self._descriptions = b""
        return Response(Kind.REGISTERED, result)

    async def _start(self, scope: RequestScope) -> Response:
        if self._phase != Phase.REGISTERED or self._descriptions:
            return error(ReplyCode.INVALID_WORKER_STATE)
        self._phase = Phase.STARTING
        self._start_attempted = True
        try:
            if self._hooks is not None:
                remote = Remote(scope) if self._use_sdk else None
                async with self._work.admit(RemoteWork(remote) if remote else None):
                    await self._hooks.start()
            self._phase = Phase.ACTIVE
            return _ok()
        except MemoryError:
            raise
        except Exception:
            return error(ReplyCode.STARTUP_FAILED)
        finally:
            if self._phase is Phase.STARTING:
                self._phase = Phase.FAILED

    async def _stop(self, scope: RequestScope) -> Response:
        if self._phase in (Phase.LOADING, Phase.STARTING, Phase.STOPPING) or self._active_calls:
            return error(ReplyCode.INVALID_WORKER_STATE)
        if self._phase is Phase.STOPPED:
            return error(self._stop_error) if self._stop_error is not None else _ok()
        self._phase = Phase.STOPPING
        try:
            try:
                if self._start_attempted and self._hooks is not None:
                    await self._hooks.stop()
            finally:
                await self._resources.close()
        except asyncio.CancelledError:
            if scope.cancellation is not None or scope.channel.done.done():
                raise
            self._stop_error = ReplyCode.STOP_FAILED
        except MemoryError:
            raise
        except Exception:
            self._stop_error = ReplyCode.STOP_FAILED
        finally:
            self._work.close()
            self._callbacks = {}
            self._descriptions = b""
            self._code.close()
            self._phase = Phase.STOPPED
        return error(self._stop_error) if self._stop_error is not None else _ok()

    async def _call(self, scope: RequestScope) -> Response:
        if self._phase is not Phase.ACTIVE:
            return error(ReplyCode.CALLBACK_FAILED)
        payload = scope.frame.payload
        address = CallbackAddress(
            cast(str, payload["interface"]),
            cast(str, payload["slot"]),
            cast(int, payload["callback"]),
        )
        callback = self._callbacks.get(address)
        if callback is None:
            return error(ReplyCode.CALLBACK_FAILED)
        self._active_calls += 1
        try:
            remote = Remote(scope, nested_handler=self) if self._use_sdk else None
            factory = self._call_factory
            port = None
            if remote is not None:
                factory = self._sdk_factory(remote)
                port = RemoteWork(remote) if address.slot not in POLICIES else None
            async with self._work.admit(port):
                result = await dispatch(scope, address, callback, factory, remote)
            try:
                encode_frame(scope.frame.reply(result.kind, result.payload))
            except WireError:
                return error(
                    ReplyCode.INVALID_ROUTE_RESULT
                    if address.interface == "routes"
                    else ReplyCode.CALLBACK_FAILED
                )
            return result
        finally:
            self._active_calls -= 1

    def _sdk_factory(self, remote: Remote) -> CallFactory:
        def factory(scope: RequestScope, context: Mapping[str, object]) -> object:
            if not context:
                raise SdkError("sdk_unavailable")
            return remote_call(scope, context, nested_handler=self, transport=remote)

        return factory


def main(fd: int, args: list[str]) -> None:
    identity = WorkerIdentity.from_arguments(args)
    worker_main(fd, identity, WorkerRuntime(identity, remote_call, use_sdk=True))
