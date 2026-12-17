"""Host-side, stdlib-only atomic publication of sanitized backup metadata."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict


class Attempt(TypedDict):
    result: str
    timestamp: str


class BackupStatus(TypedDict):
    status: str
    last_attempt: Attempt | None
    last_success_at: str | None


def utc_timestamp(value: object) -> str:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("invalid timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("timezone required")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def read_backup_status(path: Path | None) -> BackupStatus:
    empty: BackupStatus = {"status": "unconfigured", "last_attempt": None, "last_success_at": None}
    if path is None:
        return empty
    try:
        with path.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            raise ValueError("oversize metadata")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("object required")
        legacy = "schema_version" not in data
        if not legacy and (type(data["schema_version"]) is not int or data["schema_version"] != 1):
            raise ValueError("unsupported schema")
        attempt = data if legacy else data["last_attempt"]
        result = attempt["result"]
        if result not in ("success", "failure"):
            raise ValueError("invalid result")
        timestamp = utc_timestamp(attempt["timestamp"])
        success = (
            data.get("last_success_at")
            if not legacy
            else (timestamp if result == "success" else None)
        )
        if not legacy and "last_success_at" not in data:
            raise ValueError("missing success evidence")
        if success is not None:
            success = utc_timestamp(success)
            if datetime.fromisoformat(success) > datetime.fromisoformat(timestamp):
                raise ValueError("success after attempt")
        if result == "success" and success != timestamp:
            raise ValueError("inconsistent success")
        return {
            "status": "legacy" if legacy else "available",
            "last_attempt": {"result": result, "timestamp": timestamp},
            "last_success_at": success,
        }
    except FileNotFoundError:
        empty["status"] = "missing"
    except OSError:
        empty["status"] = "unreadable"
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        empty["status"] = "invalid"
    return empty


class WriterLockError(OSError):
    """A rejected or unavailable lock must stop both publication paths."""


def _check_lock(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise WriterLockError("unsafe backup status writer lock")


@contextmanager
def writer_lock(path: Path):
    # fcntl is only needed by the Unix writer. The reader is also used on Windows.
    import fcntl

    try:
        try:
            _check_lock(path.lstat())
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise WriterLockError("could not open backup status writer lock") from exc
    try:
        try:
            _check_lock(os.fstat(fd))
            fcntl.flock(fd, fcntl.LOCK_EX)
            _check_lock(os.fstat(fd))
        except OSError as exc:
            raise WriterLockError("could not acquire backup status writer lock") from exc
        yield
    finally:
        os.close(fd)


def record(directory: Path, legacy: Path, result: str, timestamp: str) -> None:
    timestamp = utc_timestamp(timestamp)
    if result not in ("success", "failure"):
        raise ValueError("invalid result")
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    directory.chmod(0o755)
    path = directory / "status.json"
    with writer_lock(directory / ".writer.lock"):
        previous = read_backup_status(path)
        if previous["status"] == "missing":
            previous = read_backup_status(legacy)
        success = timestamp if result == "success" else previous["last_success_at"]
        data = {
            "schema_version": 1,
            "last_attempt": {"result": result, "timestamp": timestamp},
            "last_success_at": success,
        }
        fd, name = tempfile.mkstemp(prefix=".status-", dir=directory)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream)
                stream.write("\n")
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
                os.fsync(stream.fileno())
            os.replace(name, path)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        record(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4])
    except WriterLockError:
        print("backup: could not publish status metadata (writer lock refused)", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError):
        print("backup: could not publish status metadata", file=sys.stderr)
        sys.exit(1)
