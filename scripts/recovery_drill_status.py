"""Read and atomically publish sanitized, host-local recovery drill evidence."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TypedDict

if __package__:
    from .write_backup_status import utc_timestamp, writer_lock
else:
    from write_backup_status import utc_timestamp, writer_lock

DRILL_FILE = "recovery-drill.json"
ACTIVE_FILE = "recovery-drill-active.json"
# The export package drill can use the reserved kind name package_import.
KINDS = ("backup_restore",)
REASONS = (
    "decrypt_failed",
    "restore_failed",
    "analyze_failed",
    "migrate_failed",
    "role_failed",
    "verify_failed",
    "counts_failed",
    "counts_differ",
    "counts_timeout",
    "interrupted",
    "inventory_invalid",
    "target_changed",
    "space_failed",
    "cleanup_failed",
)
MAX_BYTES = 65_536


class DrillAttempt(TypedDict):
    result: str
    finished_at: str
    backup_created_at: str | None
    reason: str | None
    duration_seconds: int


class DrillKind(TypedDict):
    last_attempt: DrillAttempt
    last_passed_at: str | None


class RecoveryDrillStatus(TypedDict):
    status: str
    kinds: dict[str, DrillKind]


def drill_status_path(backup_status_file: Path | None) -> Path | None:
    return backup_status_file.with_name(DRILL_FILE) if backup_status_file is not None else None


def _read_document(path: Path, limit: int) -> dict:
    # lstat distinguishes absence from a dangling link and rejects special files.
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("regular metadata file required")
    with open(path, "rb", opener=_open_metadata) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversize metadata")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("object required")
    return data


def _open_metadata(path, flags):
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("regular metadata file required")
    return fd


def _read_kinds(path: Path) -> tuple[int, dict[str, object]]:
    data = _read_document(path, MAX_BYTES)
    version = data.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported schema")
    kinds = data.get("kinds")
    if not isinstance(kinds, dict):
        raise ValueError("kinds object required")
    return version, kinds


def _validated_attempt(data: object, *, version: int = 2) -> DrillAttempt:
    if not isinstance(data, dict):
        raise ValueError("attempt object required")
    result, reason = data["result"], data["reason"]
    results = ("passed", "failed") if version == 1 else ("passed", "failed", "restored_unverified")
    if result not in results:
        raise ValueError("invalid result")
    if (result == "passed" and reason is not None) or (
        result == "failed" and reason not in REASONS
    ):
        raise ValueError("invalid reason")
    if result == "restored_unverified" and reason != "inventory_missing":
        raise ValueError("invalid reason")
    duration = data["duration_seconds"]
    if type(duration) is not int or duration < 0:
        raise ValueError("invalid duration")
    backup_at = data["backup_created_at"]
    return {
        "result": result,
        "finished_at": utc_timestamp(data["finished_at"]),
        "backup_created_at": utc_timestamp(backup_at) if backup_at is not None else None,
        "reason": reason,
        "duration_seconds": duration,
    }


def _validated_kind(data: object, *, version: int = 2) -> DrillKind:
    if not isinstance(data, dict):
        raise ValueError("kind object required")
    attempt = _validated_attempt(data["last_attempt"], version=version)
    passed_at = data["last_passed_at"]
    if passed_at is not None:
        passed_at = utc_timestamp(passed_at)
        if datetime.fromisoformat(passed_at) > datetime.fromisoformat(attempt["finished_at"]):
            raise ValueError("pass after attempt")
    if attempt["result"] == "passed" and passed_at != attempt["finished_at"]:
        raise ValueError("inconsistent pass")
    if version == 1:
        passed_at = None
        if attempt["result"] == "passed":
            attempt.update(result="restored_unverified", reason="legacy_evidence")
    return {"last_attempt": attempt, "last_passed_at": passed_at}


def read_recovery_drill(path: Path | None) -> RecoveryDrillStatus:
    empty: RecoveryDrillStatus = {"status": "unconfigured", "kinds": {}}
    if path is None:
        return empty
    try:
        active = drill_is_active(path.parent)
        try:
            version, kinds = _read_kinds(path)
        except FileNotFoundError:
            if active:
                return {"status": "in_progress", "kinds": {}}
            raise
        reports = {
            kind: _validated_kind(kinds[kind], version=version) for kind in KINDS if kind in kinds
        }
        return {"status": "in_progress" if active else "available", "kinds": reports}
    except FileNotFoundError:
        empty["status"] = "missing"
    except OSError:
        empty["status"] = "unreadable"
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        empty["status"] = "invalid"
    return empty


def record_drill(directory: Path, kind: str, attempt: DrillAttempt) -> None:
    if kind not in KINDS:
        raise ValueError("unsupported drill kind")
    attempt = _validated_attempt(attempt)
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    with writer_lock(directory / ".drill-writer.lock"):
        path = directory / DRILL_FILE
        try:
            version, kinds = _read_kinds(path)
        except FileNotFoundError:
            version, kinds = 2, {}
        previous = _validated_kind(kinds[kind], version=version) if kind in kinds else None
        if previous is not None and datetime.fromisoformat(
            previous["last_attempt"]["finished_at"]
        ) > datetime.fromisoformat(attempt["finished_at"]):
            raise ValueError("newer drill evidence already exists")
        passed_at = previous["last_passed_at"] if previous is not None else None
        if attempt["result"] == "passed":
            passed_at = attempt["finished_at"]
        kinds[kind] = _validated_kind({"last_attempt": attempt, "last_passed_at": passed_at})
        _publish(path, {"schema_version": 2, "kinds": kinds})


def active_drill_start(directory: Path) -> str | None:
    try:
        data = _read_document(directory / ACTIVE_FILE, 512)
    except FileNotFoundError:
        return None
    if (
        set(data) != {"schema_version", "kind", "started_at"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or data["kind"] != "backup_restore"
        or utc_timestamp(data["started_at"]) != data["started_at"]
    ):
        raise ValueError("invalid active drill marker")
    return data["started_at"]


def drill_is_active(directory: Path) -> bool:
    return active_drill_start(directory) is not None


def mark_drill_active(directory: Path, started_at: str) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    _publish(
        directory / ACTIVE_FILE,
        {"schema_version": 1, "kind": "backup_restore", "started_at": utc_timestamp(started_at)},
    )


def clear_drill_active(directory: Path) -> None:
    (directory / ACTIVE_FILE).unlink(missing_ok=True)
    if directory.exists():
        _sync(directory)


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, document: dict[str, object]) -> None:
    data = json.dumps(document) + "\n"
    if len(data) > MAX_BYTES:  # json.dumps escapes non-ASCII, so each character is one byte.
        raise ValueError("oversize metadata")
    fd, name = tempfile.mkstemp(prefix=".drill-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)
