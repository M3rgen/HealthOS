"""Managed child handshake and the initiating browser's single-use restart transfer."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.plugin_helper_protocol import HelperError, verified_helper

if TYPE_CHECKING:
    from app.core.auth import SessionStore
    from app.db.contracts import TransactionSessions

HANDOFF_SECONDS = 120
COMPOSE_POLICY_SECONDS = 10
CLOCK_TOLERANCE = 1.0
CHANNEL_ENV = "HEALTHOS_SUPERVISOR_FD"
_channel_lock = threading.Lock()


class RestartUnavailable(RuntimeError):
    """No supported, healthy supervisor accepted this operation."""


@dataclass(frozen=True)
class Boot:
    generation: int
    operation: UUID | None
    ready: bool
    # Sample taken by the previous supervisor after the initiating child drained.
    wall: float = 0
    monotonic: float = 0


class ManagedSupervisor:
    """The private inherited socket, never a network or filesystem command endpoint."""

    def __init__(self, descriptor: int | None) -> None:
        self.descriptor = descriptor

    @classmethod
    def from_environment(cls) -> ManagedSupervisor:
        value = os.environ.get(CHANNEL_ENV, "")
        enabled = os.environ.get("HEALTHOS_PLUGIN_MANAGED_RESTART", "auto") == "auto"
        descriptor = int(value) if value.isascii() and value.isdigit() and len(value) < 9 else -1
        return cls(descriptor if enabled and descriptor > 2 else None)

    def _exchange(self, request: str) -> list[str]:
        if self.descriptor is None:
            raise RestartUnavailable("unsupported_runtime")
        nonce = secrets.token_hex(12)
        # Duplicates share one receive queue. Match the nonce even after a timed-out request.
        with _channel_lock:
            try:
                with socket.socket(fileno=os.dup(self.descriptor)) as channel:
                    if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_DGRAM:
                        raise RestartUnavailable("unsupported_runtime")
                    channel.settimeout(1)
                    channel.send(f"{nonce} {request}".encode("ascii"))
                    reply = channel.recv(256).decode("ascii").split()
            except (OSError, ValueError, UnicodeError):
                raise RestartUnavailable("unsupported_runtime") from None
        if len(reply) < 2 or reply[0] != nonce or reply[1] != "ok":
            raise RestartUnavailable("restart_unavailable")
        return reply[2:]

    def probe(self) -> Boot:
        try:
            generation, operation, ready, wall, mono = self._exchange("probe")
            return Boot(
                int(generation),
                UUID(operation) if operation != "-" else None,
                ready == "1",
                float(wall),
                float(mono),
            )
        except (ValueError, OverflowError):
            raise RestartUnavailable("unsupported_runtime") from None

    def shutdown_remaining(self) -> float | None:
        try:
            (reported,) = self._exchange("shutdown-deadline")
            deadline = float(reported)
        except (RestartUnavailable, ValueError):
            return None
        if not math.isfinite(deadline) or deadline <= 0:
            return None
        return max(0, deadline - time.monotonic())

    def activation_supported(self, helper_socket: Path, helper_uid: int) -> bool:
        """Pair a live managed boot with the authenticated migration helper before admission."""
        try:
            if not self.probe().ready or helper_uid <= 0 or helper_uid == os.geteuid():
                return False
            with verified_helper(helper_socket, helper_uid):
                return True
        except (RestartUnavailable, HelperError):
            return False

    def restart(self, operation: UUID, generation: int) -> None:
        """Call only after managed work drained and the lifecycle persisted pending_restart."""
        self._exchange(f"restart {generation} {operation}")


class RestartContinuity:
    """One adapter per serving process, attached to app.state.plugin_restart_sessions."""

    def __init__(
        self,
        sessions: SessionStore,
        database: TransactionSessions,
        *,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sessions = sessions
        from app.db.base import Base
        from app.db.plugin_restart_sessions import RestartSessionRepository
        from app.models.plugins import PluginActivationSlot, PluginOperation, PluginRestartSession

        self.repository = RestartSessionRepository(
            database,
            slots=Base.metadata.tables[PluginActivationSlot.__tablename__],
            operations=Base.metadata.tables[PluginOperation.__tablename__],
            handoffs=Base.metadata.tables[PluginRestartSession.__tablename__],
        )
        self.lock = asyncio.Lock()
        self.wall = wall
        self.monotonic = monotonic
        self.armed_digest: str | None = None

    def _now(self, anchor: tuple[float, float], *, arming: bool = False) -> datetime | None:
        elapsed = self.monotonic() - anchor[1]
        projected = anchor[0] + elapsed
        wall = self.wall()
        if elapsed < 0 or abs(wall - projected) > CLOCK_TOLERANCE:
            return None
        utc = min(wall, projected) if arming else max(wall, projected)
        return datetime.fromtimestamp(utc, UTC)

    async def issue(self, ttl_seconds: float) -> str:
        async with self.lock:
            cookie = self.sessions.issue(ttl_seconds)
            if self.armed_digest and not self.sessions.remaining_for_digest(self.armed_digest):
                # SessionStore may have evicted the oldest login to make room.
                await self.repository.revoke({self.armed_digest})
                self.armed_digest = None
            return cookie

    async def logout(self, cookies: Sequence[str]) -> None:
        async with self.lock:
            digests = {hashlib.sha256(cookie.encode()).hexdigest() for cookie in cookies}
            # Wait for durable revocation before responding with a successful logout.
            for cookie in cookies:
                self.sessions.revoke(cookie)
            if digests:
                await self.repository.revoke(digests)
                if self.armed_digest in digests:
                    self.armed_digest = None

    async def restart(self, supervisor: ManagedSupervisor, operation: UUID, actor: str) -> None:
        async with self.lock:
            boot = await asyncio.to_thread(supervisor.probe)
            if not boot.ready:
                raise RestartUnavailable("unsupported_runtime")
            now = self._now((boot.wall, boot.monotonic), arming=True)
            remaining = self.sessions.remaining_for_digest(actor)
            if now is None or remaining <= 0:
                raise RestartUnavailable("session_expired")
            expiry = now + timedelta(seconds=remaining)
            deadline = min(expiry, now + timedelta(seconds=HANDOFF_SECONDS))
            if not await self.repository.arm(
                operation, boot.generation, actor, now, deadline, expiry
            ):
                raise RestartUnavailable("restart_not_pending")
            try:
                self.armed_digest = actor
                await asyncio.to_thread(supervisor.restart, operation, boot.generation)
            except (RestartUnavailable, asyncio.CancelledError):
                await self.repository.revoke({actor})
                self.armed_digest = None
                raise

    async def restore(self, boot: Boot) -> bool:
        """After lifecycle boot finishes and before accepting private requests."""
        async with self.lock:
            now = self._now((boot.wall, boot.monotonic)) if boot.operation is not None else None
            record = await self.repository.consume(boot.operation, boot.generation, now)
            if record is None or now is None:
                return False
            digest, expiry = record
            restore_started = self.sessions.clock()
            after = self._now((boot.wall, boot.monotonic))
            if after is None:
                return False
            return self.sessions.restore_digest(
                digest, restore_started + (expiry - after).total_seconds()
            )
