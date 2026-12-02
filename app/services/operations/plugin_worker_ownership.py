"""Local worker admission and the durable decision for a failed serving worker."""

import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID

from app.core.plugin_types import ActivationLease, PluginStateError
from app.services.operations.plugin_activation_records import (
    WORKER_FAILURE_CODES,
    WorkerFailureCode,
    WorkerPublication,
)
from app.services.operations.plugin_state_storage import (
    SHA256,
    atomic_file,
    canonical_json,
    check_id,
    private_directory,
    read_private_file,
)

logger = logging.getLogger(__name__)
_claimed: set[tuple[Path, str]] = set()


@contextmanager
def worker_claim(root: Path, owner: str) -> Iterator[None]:
    """Guard duplicate composition in this process; separate CLI processes may borrow."""
    check_id(owner)
    key = root.absolute(), owner
    if key in _claimed:
        raise PluginStateError("worker_in_use")
    _claimed.add(key)
    try:
        yield
    finally:
        _claimed.remove(key)


@dataclass(frozen=True)
class WorkerFailureMarker:
    publication: WorkerPublication
    code: WorkerFailureCode

    @staticmethod
    def name(owner: str, operation: str) -> str:
        check_id(owner)
        if str(UUID(operation)) != operation:
            raise PluginStateError("invalid_worker_failure_marker")
        return f"{owner}.{operation}"

    @property
    def plugin_id(self) -> str:
        return self.publication.lease.plugin_id

    @property
    def filename(self) -> str:
        lease = self.publication.lease
        return self.name(lease.plugin_id, lease.operation_id)

    def encode(self) -> bytes:
        lease = self.publication.lease
        return canonical_json(
            [
                lease.generation,
                lease.boot_generation,
                lease.fencing_token,
                self.publication.version,
                self.publication.archive_digest,
                self.publication.manifest_digest,
                self.code,
            ]
        )

    @classmethod
    def decode(cls, name: str, raw: bytes) -> "WorkerFailureMarker":
        owner, _, operation = name.rpartition(".")
        try:
            cls.name(owner, operation)
            generation, boot, fence, version, archive, manifest, code = json.loads(raw)
            if (
                any(type(i) is not int or i < 0 for i in (generation, boot, fence))
                or not isinstance(version, str)
                or not all(isinstance(v, str) and SHA256.fullmatch(v) for v in (archive, manifest))
                or code not in WORKER_FAILURE_CODES
            ):
                raise ValueError
        except (ValueError, TypeError):
            raise PluginStateError("invalid_worker_failure_marker") from None
        lease = ActivationLease(operation, owner, generation, boot, fence)
        return cls(
            WorkerPublication(lease, version, archive, manifest), cast(WorkerFailureCode, code)
        )


@dataclass(frozen=True)
class CorruptWorkerFailureMarker:
    plugin_id: str
    operation_id: str

    @property
    def filename(self) -> str:
        return WorkerFailureMarker.name(self.plugin_id, self.operation_id)


type FailureMarker = WorkerFailureMarker | CorruptWorkerFailureMarker


class WorkerFailureMarkers:
    def __init__(self, root: Path) -> None:
        self.root = root.parent / "worker-failures"

    def write(self, marker: WorkerFailureMarker) -> None:
        with (
            private_directory(self.root.parent) as parent,
            private_directory(self.root, create=True) as directory,
        ):
            atomic_file(directory, marker.filename, marker.encode())
            os.fsync(parent)

    def contains(self, owner: str, operation: str | None) -> bool:
        if operation is None:
            return False
        try:
            with private_directory(self.root) as directory:
                os.stat(
                    WorkerFailureMarker.name(owner, operation),
                    dir_fd=directory,
                    follow_symlinks=False,
                )
        except FileNotFoundError:
            return False
        return True

    def read_all(self) -> Iterator[FailureMarker]:
        try:
            with private_directory(self.root) as directory:
                for name in sorted(os.listdir(directory)):
                    if name.startswith("."):
                        continue
                    owner, _, operation = name.rpartition(".")
                    try:
                        WorkerFailureMarker.name(owner, operation)
                    except ValueError:
                        logger.error("worker_failure_marker_invalid")
                        continue
                    try:
                        raw = read_private_file(directory, name, 512)
                        marker: FailureMarker = WorkerFailureMarker.decode(name, raw)
                    except FileNotFoundError:
                        continue
                    except (OSError, PluginStateError):
                        logger.error("worker_failure_marker_invalid")
                        marker = CorruptWorkerFailureMarker(owner, operation)
                    yield marker
        except FileNotFoundError:
            return

    def remove(self, marker: FailureMarker) -> None:
        try:
            with private_directory(self.root) as directory:
                os.unlink(marker.filename, dir_fd=directory)
                os.fsync(directory)
        except FileNotFoundError:
            return
