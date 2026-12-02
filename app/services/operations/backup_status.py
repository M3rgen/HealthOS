"""Health report reasons derived from sanitized backup evidence."""

from scripts.write_backup_status import BackupStatus


def backup_reasons(status: BackupStatus) -> list[str]:
    """What /health says about the backups; empty when they are healthy or not tracked here."""
    if status["status"] == "missing":
        return ["backup_missing"]
    if status["status"] in ("unreadable", "invalid"):
        return ["backup_status_unreadable"]
    attempt = status["last_attempt"]
    return ["backup_failed"] if attempt is not None and attempt["result"] == "failure" else []
