"""Bounded, single-request Unix socket protocol for the HealthOS migration helper."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import struct
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from app.core.plugin_paths import PLUGIN_ID, relative_path
from app.core.plugin_types import ActivationLease, AppliedRevision

REQUEST_BYTES = 2048
RESULT_BYTES = 2 * 1024 * 1024
FRAME_SECONDS = 5
OPERATION_SECONDS = 180
DIGEST = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[A-Za-z0-9_]{1,32}")
ERROR_CODES = frozenset(
    {
        "invalid_request",
        "peer_denied",
        "stale_operation",
        "candidate_mismatch",
        "candidate_in_use",
        "helper_unavailable",
        "archive_unavailable",
        "migration_refused",
        "quarantine_required",
        "publication_failed",
        "unsafe_configuration",
    }
)


class HelperError(ValueError):
    """Only protocol-defined, value-free codes can be sent to the app."""


@dataclass(frozen=True)
class MigrationRequest:
    operation_id: str
    plugin_id: str
    archive_hash: str
    manifest_hash: str
    target_revision: str | None
    generation: int
    boot_generation: int
    fencing_token: int


@dataclass(frozen=True)
class RetirementRequest:
    operation_id: str
    plugin_id: str
    generation: int
    boot_generation: int
    fencing_token: int
    action: Literal["remove"] = "remove"


type HelperRequest = MigrationRequest | RetirementRequest


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise HelperError("invalid_request")
        result[key] = value
    return result


def decode_request(value: object) -> HelperRequest:
    if not isinstance(value, dict):
        raise HelperError("invalid_request")
    try:
        if (
            value.keys() == RetirementRequest.__dataclass_fields__.keys()
            and value["action"] == "remove"
        ):
            request = RetirementRequest(**value)
        elif value.keys() == MigrationRequest.__dataclass_fields__.keys():
            request = MigrationRequest(**value)
            if not (
                isinstance(request.archive_hash, str)
                and DIGEST.fullmatch(request.archive_hash)
                and isinstance(request.manifest_hash, str)
                and DIGEST.fullmatch(request.manifest_hash)
                and (
                    request.target_revision is None
                    or isinstance(request.target_revision, str)
                    and REVISION.fullmatch(request.target_revision)
                )
            ):
                raise ValueError
        else:
            raise ValueError
        valid = (
            isinstance(request.operation_id, str)
            and str(UUID(request.operation_id)) == request.operation_id
            and isinstance(request.plugin_id, str)
            and PLUGIN_ID.fullmatch(request.plugin_id)
            and all(
                type(n) is int and low <= n < 2**63
                for n, low in (
                    (request.generation, 1),
                    (request.boot_generation, 0),
                    (request.fencing_token, 1),
                )
            )
        )
    except (ValueError, TypeError, AttributeError):
        raise HelperError("invalid_request") from None
    if not valid:
        raise HelperError("invalid_request")
    return request


def exact_bytes(channel: socket.socket, count: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HelperError("invalid_request")
        channel.settimeout(remaining)
        chunk = channel.recv(min(65536, count - len(data)))
        if not chunk:
            raise HelperError("invalid_request")
        data.extend(chunk)
    return bytes(data)


def receive(channel: socket.socket, limit: int, seconds: int = FRAME_SECONDS) -> object:
    deadline = time.monotonic() + seconds
    size = int.from_bytes(exact_bytes(channel, 4, deadline), "big")
    if not 0 < size <= limit:
        raise HelperError("invalid_request")
    try:
        return json.loads(exact_bytes(channel, size, deadline), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise HelperError("invalid_request") from None


def send(channel: socket.socket, value: object, limit: int) -> None:
    raw = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > limit:
        raise HelperError("invalid_request")
    channel.settimeout(FRAME_SECONDS)
    channel.sendall(len(raw).to_bytes(4, "big") + raw)


def peer_uid(channel: socket.socket) -> int:
    if channel.family != socket.AF_UNIX:
        raise HelperError("peer_denied")
    if (option := getattr(socket, "SO_PEERCRED", None)) is not None:
        raw = channel.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("iII"))
        return struct.unpack("iII", raw)[1]
    if (option := getattr(socket, "LOCAL_PEERCRED", None)) is not None:
        raw = channel.getsockopt(0, option, 128)
        version, uid = struct.unpack_from("II", raw)
        if version == 0:
            return uid
    raise HelperError("peer_denied")


def valid_result_path(value: str) -> bool:
    try:
        return relative_path(value).suffix == ".py"
    except ValueError:
        return False


def response_graph(value: object) -> tuple[AppliedRevision, ...]:
    if isinstance(value, dict) and value.keys() == {"error"}:
        code = value["error"]
        raise HelperError(
            code if isinstance(code, str) and code in ERROR_CODES else "helper_unavailable"
        )
    if not isinstance(value, dict) or value.keys() != {"applied"}:
        raise HelperError("helper_unavailable")
    entries = value["applied"]
    if not isinstance(entries, list) or len(entries) > 1024:
        raise HelperError("helper_unavailable")
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"revision", "parents", "path", "sha256"}:
            raise HelperError("helper_unavailable")
        if not (
            isinstance(entry["parents"], list)
            and len(entry["parents"]) <= 8
            and all(
                isinstance(r, str) and REVISION.fullmatch(r)
                for r in (entry["revision"], *entry["parents"])
            )
            and isinstance(entry["sha256"], str)
            and DIGEST.fullmatch(entry["sha256"])
            and isinstance(entry["path"], str)
            and valid_result_path(entry["path"])
        ):
            raise HelperError("helper_unavailable")
    return tuple(cast(Sequence[AppliedRevision], entries))


def dispatched_result(
    channel: socket.socket, *, retirement: bool = False
) -> tuple[AppliedRevision, ...]:
    """A complete known reply proves the outcome. A lost reply requires reconciliation."""
    try:
        payload = receive(channel, RESULT_BYTES, OPERATION_SECONDS)
    except (OSError, HelperError):
        raise HelperError("quarantine_required") from None
    if isinstance(payload, dict) and payload.keys() == {"error"}:
        code = payload["error"]
        if isinstance(code, str) and code in ERROR_CODES:
            raise HelperError(code)
    try:
        if retirement:
            if (
                not isinstance(payload, dict)
                or payload.keys() != {"retired"}
                or payload["retired"] is not True
            ):
                raise HelperError("quarantine_required")
            return ()
        return response_graph(payload)
    except HelperError:
        raise HelperError("quarantine_required") from None


@contextmanager
def verified_helper(path: Path, helper_uid: int) -> Iterator[socket.socket]:
    """Authenticate both Unix peers and wait for the trusted helper greeting."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(FRAME_SECONDS)
            channel.connect(os.fspath(path))
            if peer_uid(channel) != helper_uid:
                raise HelperError("peer_denied")
            ready = receive(channel, REQUEST_BYTES)
            if ready == {"error": "peer_denied"}:
                raise HelperError("peer_denied")
            if ready != {"ready": True}:
                raise HelperError("helper_unavailable")
            yield channel
    except (OSError, struct.error):
        raise HelperError("helper_unavailable") from None


def request_migration(
    path: Path, request: HelperRequest, *, helper_uid: int
) -> tuple[AppliedRevision, ...]:
    """Connect to the configured local helper and authenticate its peer before sending consent."""
    payload = asdict(request)
    decode_request(payload)
    with verified_helper(path, helper_uid) as channel:
        try:
            send(channel, payload, REQUEST_BYTES)
        except OSError:
            raise HelperError("quarantine_required") from None
        return dispatched_result(channel, retirement=isinstance(request, RetirementRequest))


def retirement_client(
    path: Path, *, helper_uid: int
) -> Callable[[ActivationLease], Awaitable[None]]:
    """The application sends only the live lease. The helper retrieves the release inventory."""

    async def retire(lease: ActivationLease) -> None:
        request = RetirementRequest(
            lease.operation_id,
            lease.plugin_id,
            lease.generation,
            lease.boot_generation,
            lease.fencing_token,
        )
        await asyncio.to_thread(request_migration, path, request, helper_uid=helper_uid)

    return retire
