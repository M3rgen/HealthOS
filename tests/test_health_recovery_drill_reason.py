"""Backup and drill evidence warn independently of service health."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from support.clock import freeze_app_clock

from app.api import health
from app.core.config import Settings
from app.runtime import build_runtime
from app.services.operations.backup_status import backup_reasons, recovery_drill_reasons
from scripts.recovery_drill_status import DrillAttempt, RecoveryDrillStatus, record_drill
from scripts.write_backup_status import BackupStatus, record

NOW = datetime(2026, 10, 16, 3, 30, tzinfo=UTC)
MISSING: RecoveryDrillStatus = {"status": "missing", "kinds": {}}


def stamp(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def backup_at(at: datetime, result: str = "success") -> BackupStatus:
    return {
        "status": "available",
        "last_attempt": {"result": result, "timestamp": stamp(at)},
        "last_success_at": stamp(at) if result == "success" else None,
    }


def attempt_at(at: datetime, *, failed: bool = False) -> DrillAttempt:
    return {
        "result": "failed" if failed else "passed",
        "finished_at": stamp(at),
        "backup_created_at": None,
        "reason": "verify_failed" if failed else None,
        "duration_seconds": 40,
    }


@pytest.mark.parametrize("seconds", [-1, 0, 1])
def test_backup_stale_after_48_hours_uses_attempt_time(seconds):
    at = NOW - timedelta(hours=48, seconds=seconds)
    extra = ["backup_stale"] if seconds == 1 else []
    assert backup_reasons(backup_at(at), now=NOW) == extra
    failed = backup_at(at, "failure")
    failed["last_success_at"] = stamp(at - timedelta(days=1))
    assert backup_reasons(failed, now=NOW) == ["backup_failed", *extra]


@pytest.mark.parametrize("seconds", [-1, 0, 1])
def test_drill_stale_after_35_days(seconds):
    at = NOW - timedelta(days=35, seconds=seconds)
    drill: RecoveryDrillStatus = {
        "status": "available",
        "kinds": {"backup_restore": {"last_attempt": attempt_at(at), "last_passed_at": stamp(at)}},
    }
    expected = ["recovery_drill_stale"] if seconds == 1 else []
    assert recovery_drill_reasons(drill, backup_at(NOW), NOW) == expected


@pytest.mark.parametrize("status", ["missing", "available"])
def test_missing_drill_requires_successful_backup(status):
    drill: RecoveryDrillStatus = {"status": status, "kinds": {}}
    assert recovery_drill_reasons(drill, backup_at(NOW, "failure"), NOW) == []
    assert recovery_drill_reasons(drill, backup_at(NOW), NOW) == ["recovery_drill_missing"]


def test_failed_drill_outranks_stale_pass():
    drill: RecoveryDrillStatus = {
        "status": "available",
        "kinds": {
            "backup_restore": {
                "last_attempt": attempt_at(NOW, failed=True),
                "last_passed_at": stamp(NOW - timedelta(days=99)),
            }
        },
    }
    assert recovery_drill_reasons(drill, backup_at(NOW), NOW) == ["recovery_drill_failed"]


@pytest.mark.parametrize("status", ["invalid", "unreadable"])
def test_bad_drill_status_has_only_unreadable_reason(status):
    drill: RecoveryDrillStatus = {"status": status, "kinds": {}}
    assert recovery_drill_reasons(drill, backup_at(NOW), NOW) == [
        "recovery_drill_status_unreadable"
    ]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("missing", ["backup_missing"]),
        ("unreadable", ["backup_status_unreadable"]),
        ("invalid", ["backup_status_unreadable"]),
        ("unconfigured", []),
    ],
)
def test_backup_reasons_without_now_keep_existing_file_state_reasons(status, expected):
    backup: BackupStatus = {"status": status, "last_attempt": None, "last_success_at": None}
    assert backup_reasons(backup) == expected


def test_backup_reasons_without_now_ignore_age():
    old = NOW - timedelta(days=99)
    assert backup_reasons(backup_at(old)) == []
    assert backup_reasons(backup_at(old, "failure")) == ["backup_failed"]


@pytest.mark.parametrize("path", ["/health", "/api/status"])
@pytest.mark.parametrize("reason", ["verify_failed", "counts_timeout", "analyze_failed"])
async def test_reports_include_drill_and_age_without_changing_service_status(
    sessions, tmp_path, monkeypatch, path, reason
):
    config = Settings(_env_file=None, app_env="test", backup_status_file=tmp_path / "status.json")
    app = FastAPI()
    app.state.settings, app.state.runtime = config, build_runtime(config, sessions)
    app.include_router(health.router)
    freeze_app_clock(monkeypatch, NOW)
    record(tmp_path, tmp_path / "absent.json", "success", stamp(NOW - timedelta(days=3)))
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.get(path)
        assert missing.status_code == 200, missing.text
        assert missing.json()["recovery_drill"] == MISSING
        assert "recovery_drill_missing" in missing.json()["reasons"]

        attempt = attempt_at(NOW, failed=True) | {"reason": reason}
        record_drill(tmp_path, "backup_restore", attempt)
        attempted = await client.get(path)
        assert attempted.status_code == 200, attempted.text
        assert attempted.json()["recovery_drill"] == {
            "status": "available",
            "kinds": {"backup_restore": {"last_attempt": attempt, "last_passed_at": None}},
        }
        assert attempted.json()["status"] == missing.json()["status"]
        assert {"backup_stale", "recovery_drill_failed"} <= set(attempted.json()["reasons"])
        assert "recovery_drill_missing" not in attempted.json()["reasons"]


@pytest.mark.parametrize("path", ["/health", "/api/status"])
async def test_active_unverified_and_interrupted_keep_service_status(
    sessions, tmp_path, monkeypatch, path
):
    from scripts.recovery_drill_status import clear_drill_active, mark_drill_active

    config = Settings(_env_file=None, app_env="test", backup_status_file=tmp_path / "status.json")
    app = FastAPI()
    app.state.settings, app.state.runtime = config, build_runtime(config, sessions)
    app.include_router(health.router)
    freeze_app_clock(monkeypatch, NOW)
    earlier = NOW - timedelta(seconds=1)
    record_drill(tmp_path, "backup_restore", attempt_at(earlier))
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        before = await client.get(path)
        mark_drill_active(tmp_path, stamp(NOW))
        active = await client.get(path)
        assert active.json()["recovery_drill"] == {
            "status": "in_progress",
            "kinds": before.json()["recovery_drill"]["kinds"],
        }
        assert "recovery_drill_in_progress" in active.json()["reasons"]

        attempt = attempt_at(NOW) | {"result": "restored_unverified", "reason": "inventory_missing"}
        record_drill(tmp_path, "backup_restore", attempt)
        clear_drill_active(tmp_path)
        unverified = await client.get(path)
        assert "recovery_drill_unverified" in unverified.json()["reasons"]
        restore = unverified.json()["recovery_drill"]["kinds"]["backup_restore"]
        assert restore["last_attempt"] == attempt
        assert restore["last_passed_at"] == stamp(earlier)

        attempt = attempt_at(NOW, failed=True) | {"reason": "interrupted"}
        record_drill(tmp_path, "backup_restore", attempt)
        interrupted = await client.get(path)
        assert "recovery_drill_failed" in interrupted.json()["reasons"]
        assert (
            interrupted.json()["recovery_drill"]["kinds"]["backup_restore"]["last_attempt"]
            == attempt
        )
        assert {response.status_code for response in (before, active, unverified, interrupted)} == {
            200,
        }
        assert {
            response.json()["status"] for response in (before, active, unverified, interrupted)
        } == {
            before.json()["status"],
        }


@pytest.mark.parametrize("path", ["/health", "/api/status"])
async def test_active_marker_preserves_the_database_unavailable_response(
    sessions, tmp_path, monkeypatch, path
):
    from contextlib import asynccontextmanager

    from scripts.recovery_drill_status import mark_drill_active

    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise OSError("test database unavailable")
        yield

    config = Settings(_env_file=None, app_env="test", backup_status_file=tmp_path / "status.json")
    app = FastAPI()
    app.state.settings, app.state.runtime = config, build_runtime(config, sessions)
    app.include_router(health.router)
    monkeypatch.setattr(health, "request_session", broken)
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        before = await client.get(path)
        mark_drill_active(tmp_path, stamp(NOW))
        after = await client.get(path)
    assert before.status_code == after.status_code == 503
    assert before.json() == after.json()
