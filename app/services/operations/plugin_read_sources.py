"""Operator configuration and release-bound access to one approved HTTPS source."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import TypedDict, cast
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_http import Address, HttpTransport, PinnedTlsTransport, resolve_addresses
from app.core.plugin_http_types import PluginHttpError, Response
from app.core.plugin_paths import PLUGIN_ID
from app.core.plugin_read_http import (
    READ_SECONDS,
    ReadExchange,
    ReadSourceNetworkPolicy,
    ReadSourceTarget,
    exchange,
    valid_bearer,
)
from app.core.plugin_read_trust import (
    ReadSourceTrustError,
    read_source_problems,
    read_source_trust,
)
from app.core.plugin_types import Manifest, PluginStateError, ReadSource
from app.db.dialect import dialect_insert
from app.models.plugins import InstalledPlugin, PluginAudit, PluginReadSourceGrant, PluginVersion

from .plugin_configuration_files import (
    SECRET_BYTES,
    SecretWrite,
    file_exists,
    mutation_directory,
    secret_value,
    unlink_file,
)
from .plugin_state_storage import (
    SHA256,
    atomic_file,
    canonical_json,
    digest,
    private_directory,
    read_private_file,
    state_transaction,
)

logger = logging.getLogger(__name__)


class ReadSourceError(ValueError):
    """Value-free operator refusal."""


class ReadSourceView(TypedDict):
    endpoint: str | None
    approved: bool
    generation: int
    release_sha256: str
    descriptor: ReadSource | None
    secret_present: bool
    confirmation: str | None


@dataclass(frozen=True)
class ReadSourceRevision:
    generation: int
    release_sha256: str
    endpoint: str | None = None
    confirmation: str | None = None


@dataclass(frozen=True)
class ReadSourceBinding:
    plugin_id: str
    release_sha256: str
    installed_generation: int
    generation: int
    descriptor_sha256: str
    endpoint: str


def system_trust_transport() -> HttpTransport:
    return PinnedTlsTransport(system_trust_only=True)


def refused_transport() -> HttpTransport:
    # The same refusal as an unknown CA: the plugin sees no new code, and trust never widens.
    raise PluginHttpError("transport_failed")


def read_source_ca_unused() -> None:
    # Without an inventory no source can be approved, so the CA file is not even read.
    logger.warning("PLUGIN_READ_SOURCE_CA_UNUSED reason=no_read_source_inventory")


def read_source_transport(ca_file: Path | None) -> Callable[[], HttpTransport]:
    """Read the operator's CA file once at start; a refused file disables source reads."""
    if ca_file is None:
        return system_trust_transport
    try:
        trust = read_source_trust(ca_file)
    except ReadSourceTrustError as error:
        logger.error("PLUGIN_READ_SOURCE_CA_REFUSED code=%s", error)
        return refused_transport
    logger.warning(
        "PLUGIN_READ_SOURCE_CA_ADDED certificates=%d sha256=%s",
        trust.certificates,
        trust.sha256,
    )
    for problem in read_source_problems(trust):
        # Visibility only: OpenSSL already refuses such an anchor at every handshake.
        logger.warning("PLUGIN_READ_SOURCE_CA_WARNING code=%s", problem)
    return trust.transport


@dataclass(frozen=True)
class ReadSourceDeployment:
    inventory: Callable[[], ReadSourceNetworkPolicy]
    resolve: Callable[[str, float], Sequence[Address]] = lambda host, deadline: resolve_addresses(
        host + ".", deadline=deadline
    )
    transport: Callable[[], HttpTransport] = system_trust_transport
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class SourceSnapshot:
    owner: InstalledPlugin
    release: PluginVersion
    row: PluginReadSourceGrant | None

    @property
    def descriptor(self) -> ReadSource | None:
        return cast(Manifest, self.release.manifest).get("read_source")

    @property
    def generation(self) -> int:
        return self.row.generation if self.row else 0

    @property
    def active(self) -> bool:
        return self.owner.enabled and self.owner.state == "active"

    @property
    def binding(self) -> ReadSourceBinding | None:
        if self.descriptor is None or self.row is None:
            return None
        return ReadSourceBinding(
            self.owner.id,
            self.release.archive_sha256,
            self.owner.generation,
            self.generation,
            digest(canonical_json(self.descriptor)),
            self.row.endpoint,
        )

    @property
    def approved(self) -> bool:
        row, binding = self.row, self.binding
        return bool(
            self.active
            and row
            and binding
            and row.approved_release_sha256 == binding.release_sha256
            and row.approved_descriptor_sha256 == binding.descriptor_sha256
            and row.approved_addresses
        )


def audit_source(
    session: AsyncSession, plugin_id: str, endpoint: str, event: str, *, actor: str
) -> None:
    session.add(
        PluginAudit(
            id=str(uuid4()),
            plugin_id=plugin_id,
            actor_category=actor,
            action=event,
            result="succeeded",
            read_source_host=ReadSourceTarget.parse(endpoint).host,
        )
    )


async def invalidate_read_source(session: AsyncSession, plugin_id: str, *, actor: str) -> None:
    row = await session.get(PluginReadSourceGrant, plugin_id)
    if row is not None:
        if row.approved_release_sha256 is not None:
            audit_source(session, plugin_id, row.endpoint, "read_source_invalidate", actor=actor)
        row.generation += 1
        row.approved_release_sha256 = row.approved_descriptor_sha256 = None
        row.approved_addresses = []


async def read_source_reservations(session: AsyncSession, plugin_id: str) -> set[str]:
    manifests = await session.scalars(
        select(PluginVersion.manifest).where(PluginVersion.plugin_id == plugin_id)
    )
    return {
        manifest["read_source"]["secret"] for manifest in manifests if "read_source" in manifest
    }


async def check_read_source_reservation(
    session: AsyncSession, plugin_id: str, manifest: Manifest
) -> None:
    declared = manifest.get("read_source")
    reserved = await read_source_reservations(session, plugin_id)
    ordinary = {secret["name"] for secret in manifest.get("secrets", [])}
    if declared is not None:
        ordinary.discard(declared["secret"])
    if ordinary & reserved:
        raise ReadSourceError("read_source_secret_reserved")
    if declared is not None:
        prior = await session.scalars(
            select(PluginVersion.manifest).where(PluginVersion.plugin_id == plugin_id)
        )
        if any(
            secret["name"] == declared["secret"]
            and old.get("read_source", {}).get("secret") != declared["secret"]
            for old in prior
            for secret in old.get("secrets", ())
        ):
            raise ReadSourceError("read_source_secret_reserved")


def source_secret_name(binding: ReadSourceBinding) -> str:
    return f"{binding.plugin_id}.{digest(binding.endpoint.encode('ascii'))}.bearer"


def _read_source_secret(directory: int, filename: str) -> tuple[bytes, bytes]:
    stored = read_private_file(directory, filename, SECRET_BYTES + 65)
    owner, _, raw = stored.partition(b"\n")
    return owner, raw


def read_source_bearers(secret_root: Path) -> Iterator[str]:
    """Read retained source bearers, including those without a current approval."""
    try:
        with private_directory(secret_root / "read-sources") as directory:
            for name in os.listdir(directory):
                stem, _, suffix = name.rpartition(".")
                plugin_id, _, endpoint_hash = stem.rpartition(".")
                if (
                    suffix != "bearer"
                    or not PLUGIN_ID.fullmatch(plugin_id)
                    or not SHA256.fullmatch(endpoint_hash)
                ):
                    continue
                try:
                    owner, raw = _read_source_secret(directory, name)
                    if not SHA256.fullmatch(owner.decode("ascii")):
                        continue
                    value = secret_value(raw, 1)
                except (OSError, ValueError, PluginStateError):
                    continue
                if valid_bearer(value):
                    yield value
    except (OSError, ValueError, PluginStateError):
        return


def source_secret_owner(binding: ReadSourceBinding) -> bytes:
    return digest(
        canonical_json(
            [
                binding.installed_generation,
                binding.release_sha256,
                binding.descriptor_sha256,
            ]
        )
    ).encode("ascii")


def source_intent(plugin_id: str) -> str:
    return f".{plugin_id}.endpoint-intent"


async def source_snapshot(session: AsyncSession, plugin_id: str) -> SourceSnapshot:
    row = await session.execute(
        select(InstalledPlugin, PluginVersion, PluginReadSourceGrant)
        .join(
            PluginVersion,
            (PluginVersion.plugin_id == InstalledPlugin.id)
            & (PluginVersion.version == InstalledPlugin.current_version),
        )
        .outerjoin(PluginReadSourceGrant, PluginReadSourceGrant.plugin_id == InstalledPlugin.id)
        .where(InstalledPlugin.id == plugin_id, InstalledPlugin.state != "removed")
        .execution_options(populate_existing=True)
    )
    if (loaded := row.one_or_none()) is None:
        raise ReadSourceError("plugin_not_installed")
    return SourceSnapshot(*loaded)


def check_revision(snapshot: SourceSnapshot, revision: ReadSourceRevision) -> ReadSource:
    if snapshot.descriptor is None:
        raise ReadSourceError("read_source_not_found")
    if (snapshot.generation, snapshot.release.archive_sha256) != (
        revision.generation,
        revision.release_sha256,
    ):
        raise ReadSourceError("read_source_changed")
    return snapshot.descriptor


class PluginReadSources:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], secret_root: Path):
        self.sessions, self.secret_root = sessions, secret_root
        self.root = secret_root / "read-sources"
        self.deployment: ReadSourceDeployment | None = None
        self._running: dict[str, set[Event]] = {}

    def withdraw(self, plugin_id: str) -> None:
        for event in self._running.get(plugin_id, ()):
            event.set()

    @contextmanager
    def _watch_withdrawal(self, plugin_id: str) -> Iterator[Event]:
        cancelled = Event()
        running = self._running.setdefault(plugin_id, set())
        running.add(cancelled)
        try:
            yield cancelled
        finally:
            running.remove(cancelled)
            if not running:
                self._running.pop(plugin_id, None)

    def bearer(self, snapshot: SourceSnapshot) -> str | None:
        binding = snapshot.binding
        descriptor = snapshot.descriptor
        if binding is None or descriptor is None:
            return None
        minimum = next(
            item["min_length"]
            for item in snapshot.release.manifest["secrets"]
            if item["name"] == descriptor["secret"]
        )
        try:
            with private_directory(self.root) as directory:
                if file_exists(directory, source_intent(binding.plugin_id)):
                    return None
                owner, raw = _read_source_secret(directory, source_secret_name(binding))
                if owner != source_secret_owner(binding):
                    return None
                value = secret_value(raw, minimum)
                return value if valid_bearer(value) else None
        except (OSError, ValueError, PluginStateError):
            return None

    async def view(self, plugin_id: str) -> tuple[ReadSourceView, ReadSourceBinding | None]:
        async with self.sessions() as session:
            snapshot = await source_snapshot(session, plugin_id)
            present = self.bearer(snapshot) is not None
            view: ReadSourceView = {
                "endpoint": snapshot.row.endpoint if snapshot.row else None,
                "approved": snapshot.approved,
                "generation": snapshot.generation,
                "release_sha256": snapshot.release.archive_sha256,
                "descriptor": snapshot.descriptor,
                "secret_present": present,
                "confirmation": None,
            }
            return view, snapshot.binding if snapshot.active else None

    async def save(self, plugin_id: str, revision: ReadSourceRevision) -> None:
        try:
            target = ReadSourceTarget.parse(revision.endpoint or "")
        except PluginHttpError:
            raise ReadSourceError("invalid_read_source_endpoint") from None
        async with self.sessions() as session:
            snapshot = await source_snapshot(session, plugin_id)
            check_revision(snapshot, revision)
        if snapshot.binding and snapshot.binding.endpoint != target.endpoint:
            self.withdraw(plugin_id)
        with private_directory(self.secret_root, create=True):
            pass
        async with mutation_directory(self.root, plugin_id) as directory:
            await self._save_locked(plugin_id, revision, target, directory)

    async def _save_locked(
        self, plugin_id: str, revision: ReadSourceRevision, target: ReadSourceTarget, directory: int
    ) -> None:
        async with state_transaction(self.sessions, plugin_id) as session:
            snapshot = await source_snapshot(session, plugin_id)
            check_revision(snapshot, revision)
            marker = source_intent(plugin_id)
            prior = snapshot.binding
            if prior and prior.endpoint == target.endpoint and not file_exists(directory, marker):
                return
            self.withdraw(plugin_id)
            atomic_file(directory, marker, b"endpoint-change")
            if prior is not None:
                unlink_file(directory, source_secret_name(prior))
            unlink_file(directory, f"{plugin_id}.{digest(target.endpoint.encode('ascii'))}.bearer")
            os.fsync(directory)
            if snapshot.approved and prior:
                audit_source(
                    session, plugin_id, prior.endpoint, "read_source_invalidate", actor="operator"
                )
            await self._write(session, snapshot, target.endpoint)
        unlink_file(directory, marker)
        os.fsync(directory)

    async def _write(
        self,
        session: AsyncSession,
        snapshot: SourceSnapshot,
        endpoint: str,
        approval: Sequence[str] = (),
    ) -> None:
        binding = snapshot.binding
        values = {
            "endpoint": endpoint,
            "generation": snapshot.generation + 1,
            "approved_release_sha256": binding.release_sha256 if approval and binding else None,
            "approved_descriptor_sha256": binding.descriptor_sha256
            if approval and binding
            else None,
            "approved_addresses": list(approval),
        }
        table = PluginReadSourceGrant.__table__
        if snapshot.row is None:
            mutation = (
                dialect_insert(session, table)
                .values(plugin_id=snapshot.owner.id, **values)
                .on_conflict_do_nothing(index_elements=["plugin_id"])
            )
        else:
            mutation = (
                update(PluginReadSourceGrant)
                .where(
                    PluginReadSourceGrant.plugin_id == snapshot.owner.id,
                    PluginReadSourceGrant.generation == snapshot.generation,
                )
                .values(**values)
            )
        if (await session.scalar(mutation.returning(table.c.plugin_id))) is None:
            raise ReadSourceError("read_source_changed")

    async def approve(
        self,
        plugin_id: str,
        revision: ReadSourceRevision,
        verify: Callable[[ReadSourceBinding], None],
    ) -> None:
        deployment = self.deployment
        if deployment is None:
            raise ReadSourceError("read_source_network_unavailable")
        deadline = deployment.clock() + READ_SECONDS
        try:
            async with asyncio.timeout(READ_SECONDS):
                async with state_transaction(self.sessions, plugin_id) as session:
                    snapshot = await source_snapshot(session, plugin_id)
                    check_revision(snapshot, revision)
                    binding = snapshot.binding
                    if (
                        not snapshot.active
                        or binding is None
                        or binding.endpoint != revision.endpoint
                    ):
                        raise ReadSourceError("read_source_changed")
                    verify(binding)
                    if self.bearer(snapshot) is None:
                        raise ReadSourceError("read_source_credential_required")
                    target = ReadSourceTarget.parse(binding.endpoint)
                    addresses = await asyncio.to_thread(
                        self._addresses, deployment, target, deadline
                    )
                    verify(binding)
                    await self._write(
                        session, snapshot, binding.endpoint, [a.value for a in addresses]
                    )
                    audit_source(
                        session,
                        plugin_id,
                        binding.endpoint,
                        "read_source_approve",
                        actor="operator",
                    )
        except (TimeoutError, PluginHttpError, OSError):
            raise ReadSourceError("read_source_network_unavailable") from None

    async def revoke(self, plugin_id: str, revision: ReadSourceRevision) -> None:
        async with self.sessions() as session:
            check_revision(await source_snapshot(session, plugin_id), revision)
        self.withdraw(plugin_id)
        async with state_transaction(self.sessions, plugin_id) as session:
            snapshot = await source_snapshot(session, plugin_id)
            check_revision(snapshot, revision)
            if snapshot.binding:
                endpoint = snapshot.binding.endpoint
                await self._write(session, snapshot, endpoint)
                audit_source(session, plugin_id, endpoint, "read_source_revoke", actor="operator")

    async def credential(
        self,
        plugin_id: str,
        name: str,
        change: SecretWrite | None,
        verify: Callable[[ReadSourceBinding], None],
    ) -> None:
        with private_directory(self.secret_root, create=True):
            pass
        async with mutation_directory(self.root, plugin_id) as directory:
            async with state_transaction(self.sessions, plugin_id) as session:
                snapshot = await source_snapshot(session, plugin_id)
                binding, descriptor = snapshot.binding, snapshot.descriptor
                if binding is None or descriptor is None or name != descriptor["secret"]:
                    raise ReadSourceError("read_source_changed")
                verify(binding)
                marker = source_intent(plugin_id)
                if file_exists(directory, marker):
                    raise ReadSourceError("read_source_changed")
                filename = source_secret_name(binding)
                self.withdraw(plugin_id)
                if change is None:
                    atomic_file(directory, marker, b"credential-remove")
                    unlink_file(directory, filename)
                    os.fsync(directory)
                else:
                    value = change.value
                    present = self.bearer(snapshot) is not None
                    if change.rotate != present:
                        reason = "secret_already_set" if present else "secret_not_set"
                        raise ReadSourceError(reason)
                    minimum = next(
                        item["min_length"]
                        for item in snapshot.release.manifest["secrets"]
                        if item["name"] == name
                    )
                    if not valid_bearer(value) or len(value) < minimum:
                        raise ReadSourceError("secret_unavailable")
                    atomic_file(directory, marker, b"credential-set")
                    atomic_file(
                        directory,
                        filename,
                        source_secret_owner(binding) + b"\n" + value.encode("ascii"),
                    )
                if snapshot.approved:
                    audit_source(
                        session,
                        plugin_id,
                        binding.endpoint,
                        "read_source_invalidate",
                        actor="operator",
                    )
                await self._write(session, snapshot, binding.endpoint)
            unlink_file(directory, marker)
            os.fsync(directory)

    async def bind(
        self,
        plugin_id: str,
        release_sha256: str,
        installed_generation: int,
        deadline: float,
        active: Callable[[], bool],
    ) -> ApprovedReadHttp | None:
        deployment = self.deployment
        if deployment is None or not active():
            return None
        try:
            async with asyncio.timeout(min(READ_SECONDS, deadline - deployment.clock())):
                async with self.sessions() as session:
                    snapshot = await source_snapshot(session, plugin_id)
                    binding = snapshot.binding
                    if (
                        binding is not None
                        and binding.release_sha256 == release_sha256
                        and binding.installed_generation == installed_generation
                        and snapshot.approved
                        and self.bearer(snapshot) is not None
                        and active()
                    ):
                        return ApprovedReadHttp(self, binding, deployment, deadline, active)
        except (ReadSourceError, TimeoutError):
            return None
        return None

    @staticmethod
    def _addresses(
        deployment: ReadSourceDeployment, target: ReadSourceTarget, deadline: float
    ) -> tuple[Address, ...]:
        inventory = deployment.inventory()
        if deployment.clock() >= deadline:
            raise PluginHttpError("response_deadline")
        if not inventory.permits_host(target.host):
            raise PluginHttpError("forbidden_address")
        return inventory.select(target.host, deployment.resolve(target.host, deadline))

    async def request(
        self, binding: ReadSourceBinding, path: str, call: ApprovedReadHttp
    ) -> Response:
        deadline = min(call.deadline, call.deployment.clock() + READ_SECONDS)
        try:
            with self._watch_withdrawal(binding.plugin_id) as cancelled:
                async with asyncio.timeout(deadline - call.deployment.clock()):
                    async with state_transaction(self.sessions, binding.plugin_id) as session:
                        result = await self._exchange(session, call, path, deadline, cancelled)
                    if cancelled.is_set() or not call.active():
                        raise PluginHttpError("network_disabled")
                    return result
        except TimeoutError:
            raise PluginHttpError("response_deadline") from None
        except PluginHttpError:
            raise
        except Exception:
            raise PluginHttpError("network_disabled") from None

    async def approval_current(self, binding: ReadSourceBinding) -> bool:
        """Re-read the grant after dispatch, without using the expired callback admission."""
        try:
            with self._watch_withdrawal(binding.plugin_id) as cancelled:
                async with asyncio.timeout(READ_SECONDS):
                    async with state_transaction(self.sessions, binding.plugin_id) as session:
                        snapshot = await source_snapshot(session, binding.plugin_id)
                        approved = (
                            snapshot.binding == binding
                            and snapshot.approved
                            and self.bearer(snapshot) is not None
                        )
                return approved and not cancelled.is_set()
        except Exception:
            return False

    async def _exchange(
        self,
        session: AsyncSession,
        call: ApprovedReadHttp,
        path: str,
        deadline: float,
        cancelled: Event,
    ) -> Response:
        binding = call.binding
        snapshot = await source_snapshot(session, binding.plugin_id)
        token = self.bearer(snapshot)
        row = snapshot.row
        if (
            not call.active()
            or cancelled.is_set()
            or snapshot.binding != binding
            or not snapshot.approved
            or token is None
            or row is None
        ):
            raise PluginHttpError("network_disabled")
        target = ReadSourceTarget.parse(binding.endpoint)
        approved = frozenset(row.approved_addresses)

        def perform() -> Response:
            addresses = self._addresses(call.deployment, target, deadline)
            if not {a.value for a in addresses} <= approved:
                raise PluginHttpError("forbidden_address")
            return exchange(
                ReadExchange(
                    target,
                    path,
                    addresses[0],
                    token,
                    deadline,
                    lambda: not cancelled.is_set() and call.active(),
                ),
                call.deployment.transport(),
                clock=call.deployment.clock,
            )

        pending = asyncio.create_task(asyncio.to_thread(perform))
        try:
            result = await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled.set()
            while not pending.done():
                try:
                    await asyncio.wait((pending,))
                except asyncio.CancelledError:
                    continue
            if not pending.cancelled():
                pending.exception()
            raise
        current = await source_snapshot(session, binding.plugin_id)
        if (
            cancelled.is_set()
            or not call.active()
            or current.binding != binding
            or not current.approved
        ):
            raise PluginHttpError("network_disabled")
        return result


@dataclass(frozen=True)
class ApprovedReadHttp:
    service: PluginReadSources
    binding: ReadSourceBinding
    deployment: ReadSourceDeployment
    deadline: float
    active: Callable[[], bool]

    async def request(self, method: str, url: str, **options: object) -> Response:
        path = self.request_path(method, url, options)
        return await self.service.request(self.binding, path, self)

    def request_path(self, method: str, url: str, options: dict[str, object]) -> str:
        if method != "GET":
            raise PluginHttpError("invalid_http_method")
        if options.keys() - {"headers", "body", "json", "idempotency_key"} or any(
            value is not None for value in options.values()
        ):
            raise PluginHttpError("invalid_request_headers")
        target = ReadSourceTarget.parse(self.binding.endpoint)
        return target.request_target(url)


@dataclass
class ToolReadHttp:
    """One validated exchange attempt, even if the transport fails."""

    _client: ApprovedReadHttp
    _used: bool = field(default=False, init=False)
    _received: bool = field(default=False, init=False)

    async def request(self, method: str, url: str, **options: object) -> Response:
        client = self._client
        path = client.request_path(method, url, options)
        if self._used:
            raise PluginHttpError("network_disabled")
        self._used = True
        result = await client.service.request(client.binding, path, client)
        self._received = True
        return result

    async def approval_current(self) -> bool:
        client = self._client
        return not self._received or await client.service.approval_current(client.binding)
