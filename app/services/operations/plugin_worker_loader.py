"""Host-side verification and admission of a worker's complete registration set."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import cast

from app.core.plugin_dispatch_port import Dispatch
from app.core.plugin_paths import frontend_assets, frontend_strings
from app.core.plugin_types import DEFAULT_BUDGETS, Budgets, LegacySourceBinding
from app.core.plugin_validation import (
    PluginValidationError,
    bounded_integer,
    bounded_value,
    reject_constant,
    unique_object,
)
from app.core.plugin_wire import (
    CancelReason,
    Frame,
    Json,
    Kind,
    Payload,
    ReplyCode,
    WorkerCode,
    is_integer,
)
from app.core.plugin_wire_values import MAX_CHUNK, WireError, decode_bytes, encode_bytes
from app.services.operations.plugin_development_tree import checkout_tree
from app.services.operations.plugin_loader import (
    LoadedPlugin,
    PluginLoadError,
    RecordedPlugin,
    verify_tree,
)
from app.services.operations.plugin_process import START_SECONDS, PluginProcess, WorkerIdentity
from app.services.operations.plugin_process_watch import (
    Handler,
    RequestScope,
    Response,
    WorkerUnavailable,
)
from app.services.operations.plugin_registry import (
    POLICIES,
    CallbackAddress,
    PluginRegistry,
    RegistrationBuilder,
    descriptor_value,
    restore_descriptors,
)
from app.services.operations.plugin_worker_work import StartupWork, WorkLease, runtime_work_lease

MAX_METADATA = 4 * 1024 * 1024
LOAD_STREAM = 1
LOAD_FIELDS = {
    "root",
    "helper_uid",
    "record",
    "approved",
    "settings",
    "budgets",
    "bindings",
    "development",
}


def metadata_bytes(value: object) -> bytes:
    checked = bounded_value(value, postgres=True)
    data = json.dumps(checked, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if not 0 < len(data) <= MAX_METADATA:
        raise PluginLoadError("registration_limit")
    return data


def read_metadata(data: bytes) -> Json:
    if not 0 < len(data) <= MAX_METADATA:
        raise WireError()
    try:
        document = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_int=bounded_integer,
            parse_constant=reject_constant,
        )
        return bounded_value(document, postgres=True)
    except (ValueError, RecursionError):
        # Only the checked JSON value can cross into semantic validation.
        raise WireError() from None


@dataclass(frozen=True)
class ApprovedRelease:
    plugin_id: str
    version: str
    archive_sha256: str
    manifest_sha256: str
    generation: int

    @classmethod
    def from_record(cls, record: RecordedPlugin) -> ApprovedRelease:
        return cls(
            record.plugin_id,
            record.version,
            record.archive_sha256,
            record.manifest_sha256,
            record.generation,
        )


@dataclass(frozen=True)
class LoadCandidate:
    root: Path
    helper_uid: int
    record: RecordedPlugin
    approved: ApprovedRelease
    settings: Payload
    budgets: Budgets
    bindings: Mapping[str, LegacySourceBinding]
    development: bool = False

    def encode(self) -> bytes:
        record = asdict(self.record)
        del record["receiver_owner"]
        return metadata_bytes(
            dict(
                root=str(self.root),
                helper_uid=self.helper_uid,
                record=record,
                approved=asdict(self.approved),
                settings=self.settings,
                budgets=asdict(self.budgets),
                development=self.development,
                bindings={key: asdict(value) for key, value in self.bindings.items()},
            )
        )

    @classmethod
    def decode(cls, document: Json) -> LoadCandidate:
        if not isinstance(document, dict) or document.keys() != LOAD_FIELDS:
            raise WireError()
        parts = [document[key] for key in ("record", "approved", "settings", "budgets", "bindings")]
        root, uid = document["root"], document["helper_uid"]
        development = document["development"]
        if (
            not isinstance(root, str)
            or type(development) is not bool
            or not is_integer(uid)
            or not all(isinstance(p, dict) for p in parts)
        ):
            raise WireError()
        record, approved, settings, budgets, bindings = cast(list[Payload], parts)
        if "receiver_owner" in record or not isinstance(record.get("manifest"), dict):
            raise WireError()
        if not all(isinstance(value, dict) for value in bindings.values()):
            raise WireError()
        return cls(
            Path(root),
            cast(int, uid),
            RecordedPlugin(**cast(dict, record)),
            ApprovedRelease(**cast(dict, approved)),
            settings,
            Budgets(**cast(dict, budgets)),
            {key: LegacySourceBinding(**cast(dict, value)) for key, value in bindings.items()},
            development,
        )

    def check(self, identity: WorkerIdentity) -> None:
        evidence = ApprovedRelease.from_record(self.record)
        if self.approved != evidence or (
            identity.generation,
            identity.archive_digest,
            identity.manifest_digest,
        ) != (evidence.generation, evidence.archive_sha256, evidence.manifest_sha256):
            raise PluginLoadError("candidate_invalidated")


def registration_chunk(data: bytes, offset: int) -> Payload:
    raw = data[offset : offset + MAX_CHUNK]
    return {"length": len(data), "offset": offset, **encode_bytes(raw)}


async def pull_candidate(scope: RequestScope, length: int) -> LoadCandidate:
    data = bytearray()
    while len(data) < length:
        offset = len(data)
        frame = await scope.request(
            Kind.NEXT, {"stream": LOAD_STREAM, "offset": offset}, deadline=scope.deadline
        )
        if frame.kind != Kind.DATA:
            raise WireError()
        raw = decode_bytes({key: frame.payload[key] for key in ("base64", "raw_len")})
        if len(raw) != min(MAX_CHUNK, length - offset):
            raise WireError()
        data.extend(raw)
    return LoadCandidate.decode(read_metadata(bytes(data)))


async def _registered(process: PluginProcess, data: bytes, deadline: float) -> Json:
    sent = 0

    async def serve(scope: RequestScope) -> Response:
        nonlocal sent
        if (
            scope.frame.kind != Kind.NEXT
            or scope.frame.payload != {"offset": sent, "stream": LOAD_STREAM}
            or sent >= len(data)
        ):
            raise WireError()
        raw = data[sent : sent + MAX_CHUNK]
        response = Response(Kind.DATA, {"offset": sent, **encode_bytes(raw)})
        sent += len(raw)
        return response

    frame = await process.request(
        Kind.LOAD, {"offset": 0, "length": len(data)}, deadline=deadline, handler=serve
    )
    _raise_reply(frame)
    if sent != len(data):
        raise WireError()
    length = frame.payload["length"]
    if not is_integer(length, 1, MAX_METADATA):
        raise WireError()
    size = cast(int, length)
    descriptions = bytearray()
    while True:
        _take_chunk(frame, descriptions, size)
        if len(descriptions) == size:
            return read_metadata(bytes(descriptions))
        frame = await process.request(Kind.LOAD, {"offset": len(descriptions)}, deadline=deadline)
        _raise_reply(frame)


def _take_chunk(frame: Frame, data: bytearray, size: int) -> None:
    offset = len(data)
    if frame.payload["offset"] != offset or frame.payload["length"] != size:
        raise WireError()
    raw = decode_bytes({key: frame.payload[key] for key in ("base64", "raw_len")})
    if len(raw) != min(MAX_CHUNK, size - offset):
        raise WireError()
    data.extend(raw)


def _raise_reply(frame: Frame) -> None:
    if frame.kind == Kind.ERR:
        raise PluginLoadError(ReplyCode(cast(str, frame.payload["code"])).value)


class CandidateStopFailed(PluginLoadError):
    """START failed with this code, and the candidate did not stop cleanly."""


async def _start_worker(process: PluginProcess, startup: StartupWork, deadline: float) -> None:
    try:
        async with startup.stack:
            _raise_reply(
                await process.request(Kind.START, {}, deadline=deadline, handler=startup.handle)
            )
    except PluginLoadError as error:
        if await process.close(deadline=deadline) is not None:
            raise CandidateStopFailed(str(error)) from None
        raise


@dataclass(frozen=True)
class AsyncCallbackProxy:
    address: CallbackAddress

    async def __call__(self, *args: object) -> object:
        raise RuntimeError("worker callback requires a dispatcher")


@dataclass(frozen=True)
class PolicyCallbackProxy:
    address: CallbackAddress

    def __call__(self, *args: object) -> object:
        raise RuntimeError("worker policy requires an async dispatcher")


def callback_proxy(address: CallbackAddress) -> Callable:
    return PolicyCallbackProxy(address) if address.slot in POLICIES else AsyncCallbackProxy(address)


class WorkerPlugin:
    """Keep the host asset lease until the owner has collected the process."""

    def __init__(
        self,
        process: PluginProcess,
        assets: LoadedPlugin,
        owner: object,
        *,
        dispatch_factory: Callable[[WorkerPlugin, int], Dispatch],
        work_lease: WorkLease | None = None,
    ):
        self.process = process
        self.work_lease = work_lease
        self.record = assets.record
        self.registrations = assets.registrations
        self.strings = assets.strings
        self._assets = assets
        self._owner = owner
        self._closed = asyncio.create_task(self._watch())
        dispatch = dispatch_factory(self, self.record.generation)
        self.registrations = replace(
            assets.registrations, dispatch=dispatch, archive_sha256=assets.record.archive_sha256
        )

    async def _watch(self) -> WorkerCode | ReplyCode | None:
        try:
            return await self.process.wait_closed()
        finally:
            self._assets.close()

    async def wait_closed(self) -> WorkerCode | ReplyCode | None:
        return await asyncio.shield(self._closed)

    async def close(self, *, deadline: float | None = None) -> WorkerCode | ReplyCode | None:
        try:
            await self.process.close(deadline=deadline)
        finally:
            outcome = await self.wait_closed()
        return outcome

    @property
    def available(self) -> bool:
        return self.process.available

    async def wait_unavailable(self) -> None:
        await self.process.wait_unavailable()

    async def abort(self) -> None:
        try:
            await self.process.abort()
        finally:
            await self.wait_closed()

    async def read_asset(self, name: str) -> bytes:
        if self.process.returncode is not None:
            raise PluginLoadError("asset_unavailable")
        data = await self._assets.read_asset(name)
        if self.process.returncode is not None:
            raise PluginLoadError("asset_unavailable")
        return data

    def address(self, proxy: object, generation: int) -> CallbackAddress:
        if not isinstance(proxy, (AsyncCallbackProxy, PolicyCallbackProxy)):
            raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)
        if proxy.address.owner is not self._owner or generation != self.record.generation:
            raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)
        return proxy.address

    async def call(
        self,
        address: CallbackAddress,
        args: list[Json],
        context: Payload | None,
        *,
        deadline: float,
        handler: Handler | None = None,
    ) -> Frame:
        if address.owner is not self._owner:
            raise PluginLoadError(ReplyCode.INVALID_CALLBACK_OWNER.value)
        return await self.process.request(
            Kind.CALL,
            dict(
                interface=address.interface,
                slot=address.slot,
                callback=address.id,
                args=args,
                context=context,
                remaining_ms=1,
            ),
            deadline=deadline,
            handler=handler,
        )


@dataclass(frozen=True)
class _VerifiedAssets:
    lease: ExitStack
    tree: int
    strings: dict[str, dict[str, str]]
    hashes: dict[str, str]


def _discard_assets(task: asyncio.Task[_VerifiedAssets]) -> None:
    # The caller already reported a deadline or cancellation. Release any late lease.
    if not task.cancelled() and task.exception() is None:
        task.result().lease.close()


class WorkerLoader:
    development = False

    def __init__(
        self,
        code_root: Path,
        helper_uid: int,
        host_version: str,
        *,
        dispatch_factory: Callable[[WorkerPlugin, int], Dispatch],
        budgets: Budgets = DEFAULT_BUDGETS,
    ):
        self.root = code_root
        self.helper_uid = helper_uid
        self.version = host_version
        self.dispatch_factory = dispatch_factory
        self.budgets = budgets

    async def start(
        self,
        record: RecordedPlugin,
        builder: RegistrationBuilder,
        registry: PluginRegistry,
        *,
        approved: ApprovedRelease,
        deadline: float | None = None,
    ) -> WorkerPlugin:
        loop = asyncio.get_running_loop()
        end = loop.time() + min(self.budgets.startup_seconds, START_SECONDS)
        if deadline is not None:
            end = min(end, deadline)
        identity = WorkerIdentity(
            1, self.version, record.generation, record.archive_sha256, record.manifest_sha256
        )
        candidate = LoadCandidate(
            self.root,
            self.helper_uid,
            record,
            approved,
            cast(Payload, descriptor_value(builder.context.settings)),
            builder.context.budgets,
            builder.worker_bindings(),
            self.development,
        )
        candidate.check(identity)
        if not builder.matches_manifest(record.manifest):
            raise PluginLoadError("candidate_invalidated")
        with ExitStack() as stack:
            try:
                payload = candidate.encode()
                verified = await self._verify_before(record, end)
                stack.enter_context(verified.lease)
            except (OSError, ValueError, TypeError):
                raise PluginLoadError("candidate_invalidated") from None
            left = end - loop.time()
            if left <= 0:
                raise WorkerUnavailable(WorkerCode.TIMEOUT)
            process = await PluginProcess.start(identity, startup_seconds=left)
            cleanup = True
            try:
                try:
                    descriptions = await _registered(process, payload, end)
                except WireError:
                    await process.close(deadline=loop.time())
                    raise WorkerUnavailable(WorkerCode.PROTOCOL) from None
                owner = object()
                try:
                    registrations = restore_descriptors(
                        builder,
                        descriptions,
                        lambda address: callback_proxy(replace(address, owner=owner)),
                    )
                    registry.preflight(registrations)
                except (PluginValidationError, TypeError):
                    raise PluginLoadError("setup_failed") from None
                work_lease = runtime_work_lease(builder.context.work)
                startup = StartupWork(work_lease)
                await _start_worker(process, startup, end)
                assets = LoadedPlugin(
                    record,
                    registrations,
                    stack.pop_all(),
                    self.budgets,
                    verified.tree,
                    MappingProxyType(verified.hashes),
                    verified.strings,
                )
                result = WorkerPlugin(
                    process,
                    assets,
                    owner,
                    dispatch_factory=self.dispatch_factory,
                    work_lease=work_lease,
                )
                cleanup = False
                return result
            except asyncio.CancelledError as error:
                if error.args == (CancelReason.SHUTDOWN,):
                    cleanup = False
                    await process.abort()
                raise
            finally:
                if cleanup:
                    await process.close(deadline=end)

    async def _verify_before(self, record: RecordedPlugin, deadline: float) -> _VerifiedAssets:
        loop = asyncio.get_running_loop()
        if deadline <= loop.time():
            raise WorkerUnavailable(WorkerCode.TIMEOUT)
        task = asyncio.create_task(self._verify_assets(record))
        try:
            done, _ = await asyncio.wait((task,), timeout=deadline - loop.time())
        except asyncio.CancelledError:
            task.add_done_callback(_discard_assets)
            raise
        if task in done:
            return task.result()
        task.add_done_callback(_discard_assets)
        raise WorkerUnavailable(WorkerCode.TIMEOUT)

    async def _verify_assets(self, record: RecordedPlugin) -> _VerifiedAssets:
        from app.services.operations.plugin_catalog import await_worker

        with ExitStack() as stack:
            tree, strings, hashes = await await_worker(
                asyncio.to_thread(self._assets, record, stack)
            )
            return _VerifiedAssets(stack.pop_all(), tree, strings, hashes)

    def _assets(
        self, record: RecordedPlugin, stack: ExitStack
    ) -> tuple[int, dict[str, dict[str, str]], dict[str, str]]:
        if self.development:
            actual, tree, inventory = checkout_tree(self.root, self.version, stack)
            if actual != record:
                raise PluginLoadError("candidate_invalidated")
            manifest = actual.manifest
        else:
            tree, inventory, manifest = verify_tree(
                self.root, self.helper_uid, self.version, record, stack
            )
        frontend = manifest.get("frontend")
        if frontend is None:
            return tree, {}, {}
        strings = frontend_strings(tree, frontend, inventory=inventory)
        hashes = {name: inventory[name] for name in frontend_assets(frontend)}
        return tree, strings, hashes
