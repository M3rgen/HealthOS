"""Health report reasons derived from sanitized backup evidence."""

from datetime import datetime, timedelta

from scripts.recovery_drill_status import RecoveryDrillStatus
from scripts.write_backup_status import BackupStatus

BACKUP_STALE_AFTER = timedelta(hours=48)
RECOVERY_DRILL_STALE_AFTER = timedelta(days=35)


def backup_reasons(status: BackupStatus, *, now: datetime | None = None) -> list[str]:
    """What /health says about the backups; empty when they are healthy or not tracked here."""
    if status["status"] == "missing":
        return ["backup_missing"]
    if status["status"] in ("unreadable", "invalid"):
        return ["backup_status_unreadable"]
    attempt = status["last_attempt"]
    reasons = ["backup_failed"] if attempt is not None and attempt["result"] == "failure" else []
    if (
        now is not None
        and attempt is not None
        and now - datetime.fromisoformat(attempt["timestamp"]) > BACKUP_STALE_AFTER
    ):
        reasons.append("backup_stale")
    return reasons


def recovery_drill_reasons(
    drill: RecoveryDrillStatus, backup: BackupStatus, now: datetime
) -> list[str]:
    if drill["status"] in ("invalid", "unreadable"):
        return ["recovery_drill_status_unreadable"]
    if drill["status"] == "in_progress":
        return ["recovery_drill_in_progress"]
    restore = drill["kinds"].get("backup_restore")
    if restore is None:
        return ["recovery_drill_missing"] if backup["last_success_at"] is not None else []
    if restore["last_attempt"]["result"] == "failed":
        return ["recovery_drill_failed"]
    if restore["last_attempt"]["result"] == "restored_unverified":
        return ["recovery_drill_unverified"]
    passed_at = restore["last_passed_at"]
    if (
        passed_at is not None
        and now - datetime.fromisoformat(passed_at) > RECOVERY_DRILL_STALE_AFTER
    ):
        return ["recovery_drill_stale"]
    return []
