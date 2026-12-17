"""The drill file retains the last proven recovery and exposes only validated metadata."""

import builtins
import json
import os
import stat

import pytest

from scripts import recovery_drill_status as drill
from scripts.write_backup_status import WriterLockError

FIRST = "2026-10-12T05:10:00Z"
SECOND = "2026-10-13T04:30:01Z"
PASSED: drill.DrillAttempt = {
    "result": "passed",
    "finished_at": FIRST,
    "backup_created_at": "2026-10-12T03:31:00Z",
    "reason": None,
    "duration_seconds": 2400,
}
FAILED: drill.DrillAttempt = {
    "result": "failed",
    "finished_at": SECOND,
    "backup_created_at": None,
    "reason": "decrypt_failed",
    "duration_seconds": 0,
}


def document(attempt=PASSED, passed_at=FIRST, *, version=2):
    return {
        "schema_version": version,
        "kinds": {"backup_restore": {"last_attempt": attempt, "last_passed_at": passed_at}},
    }


def test_missing_and_unconfigured_drill_paths(tmp_path):
    path = drill.drill_status_path(tmp_path / "operator-status.json")
    assert path == tmp_path / "recovery-drill.json"
    assert drill.read_recovery_drill(path) == {"status": "missing", "kinds": {}}
    assert drill.drill_status_path(None) is None
    assert drill.read_recovery_drill(None) == {"status": "unconfigured", "kinds": {}}


def test_permission_error_is_unreadable(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        raise PermissionError("private path")

    (tmp_path / drill.DRILL_FILE).touch()
    monkeypatch.setattr(builtins, "open", deny)
    assert drill.read_recovery_drill(tmp_path / drill.DRILL_FILE) == {
        "status": "unreadable",
        "kinds": {},
    }


@pytest.mark.parametrize("body", [b"{", b" " * 65_536 + b"{}"], ids=["bad-json", "over-64-kib"])
def test_bad_json_or_oversize_file_is_invalid(tmp_path, body):
    path = tmp_path / drill.DRILL_FILE
    path.write_bytes(body)
    assert drill.read_recovery_drill(path) == {"status": "invalid", "kinds": {}}


@pytest.mark.parametrize("version", [3, True, 1.0, 2.0])
def test_schema_version_must_be_supported_integer(tmp_path, version):
    path = tmp_path / drill.DRILL_FILE
    path.write_text(json.dumps(document() | {"schema_version": version}))
    assert drill.read_recovery_drill(path) == {"status": "invalid", "kinds": {}}


@pytest.mark.parametrize(
    ("attempt", "passed_at"),
    [
        (PASSED | {"duration_seconds": True}, FIRST),
        (PASSED | {"duration_seconds": -1}, FIRST),
        (PASSED | {"reason": "restore_failed"}, FIRST),
        (PASSED | {"finished_at": "2026-10-12T05:10:00"}, FIRST),
        (PASSED | {"backup_created_at": "2026-10-12T03:31:00"}, FIRST),
        (PASSED, "2026-10-12T05:09:59Z"),
        (FAILED, "2026-10-13T04:30:02Z"),
        (FAILED | {"reason": None}, FIRST),
        (FAILED | {"reason": "private error message"}, FIRST),
    ],
    ids=[
        "bool-duration",
        "negative-duration",
        "pass-with-reason",
        "naive-finish",
        "naive-backup-time",
        "inconsistent-pass",
        "pass-after-failure",
        "failure-without-reason",
        "unknown-reason",
    ],
)
def test_inconsistent_attempt_is_invalid(tmp_path, attempt, passed_at):
    path = tmp_path / drill.DRILL_FILE
    path.write_text(json.dumps(document(attempt, passed_at)))
    assert drill.read_recovery_drill(path) == {"status": "invalid", "kinds": {}}


def test_unknown_kind_is_ignored_and_preserved(tmp_path):
    path = tmp_path / drill.DRILL_FILE
    future = {"package_import": {"future_shape": [1, {"label": "package"}]}}
    path.write_text(json.dumps({"schema_version": 1, "kinds": future}))
    assert drill.read_recovery_drill(path) == {"status": "available", "kinds": {}}
    drill.record_drill(tmp_path, "backup_restore", PASSED)
    expected = document()
    assert json.loads(path.read_text()) == expected | {"kinds": expected["kinds"] | future}
    assert drill.read_recovery_drill(path) == {"status": "available", "kinds": expected["kinds"]}


def test_known_attempt_fields_are_sanitized_on_read_and_write(tmp_path):
    path = tmp_path / drill.DRILL_FILE
    extra = {"file": "/private/backup.dump", "message": "private error message"}
    attempt = PASSED | extra | {"finished_at": "2026-10-12T07:10:00+02:00"}
    path.write_text(json.dumps(document(attempt)))
    assert drill.read_recovery_drill(path) == {"status": "available", "kinds": document()["kinds"]}
    drill.record_drill(tmp_path, "backup_restore", attempt)
    assert json.loads(path.read_text()) == document()


def test_failure_retains_the_previous_pass_and_open_reader_keeps_original_inode(tmp_path):
    drill.record_drill(tmp_path, "backup_restore", PASSED)
    path = tmp_path / drill.DRILL_FILE
    with path.open() as original:
        drill.record_drill(tmp_path, "backup_restore", FAILED)
        assert path.stat().st_ino != os.fstat(original.fileno()).st_ino
        assert json.load(original) == document()
    assert json.loads(path.read_text()) == document(FAILED)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert {item.name for item in tmp_path.iterdir()} == {drill.DRILL_FILE, ".drill-writer.lock"}


def test_first_failure_has_no_pass_evidence(tmp_path):
    drill.record_drill(tmp_path, "backup_restore", FAILED)
    assert json.loads((tmp_path / drill.DRILL_FILE).read_text()) == document(FAILED, None)


@pytest.mark.parametrize("failure", ["replace", "fsync"])
def test_write_failure_preserves_evidence_and_removes_temporary_file(
    tmp_path, monkeypatch, failure
):
    drill.record_drill(tmp_path, "backup_restore", PASSED)

    def fail(*args):
        raise OSError("private error message")

    monkeypatch.setattr(os, failure, fail)
    with pytest.raises(OSError):
        drill.record_drill(tmp_path, "backup_restore", FAILED)
    assert json.loads((tmp_path / drill.DRILL_FILE).read_text()) == document()
    assert {item.name for item in tmp_path.iterdir()} == {drill.DRILL_FILE, ".drill-writer.lock"}


def test_writer_rejects_an_unrecognized_reason_before_publishing(tmp_path):
    with pytest.raises(ValueError, match="invalid reason"):
        drill.record_drill(tmp_path, "backup_restore", FAILED | {"reason": "private error message"})
    assert not list(tmp_path.iterdir())


def test_writer_refuses_a_lock_owned_by_another_user(tmp_path, monkeypatch):
    lock = tmp_path / ".drill-writer.lock"
    lock.write_bytes(b"keep lock bytes")
    other_uid = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: other_uid)
    with pytest.raises(WriterLockError):
        drill.record_drill(tmp_path, "backup_restore", PASSED)
    assert lock.read_bytes() == b"keep lock bytes"
    assert not (tmp_path / drill.DRILL_FILE).exists()


def test_v1_pass_is_legacy_and_cannot_supply_v2_pass_time(tmp_path):
    path = tmp_path / drill.DRILL_FILE
    path.write_text(json.dumps(document(version=1)))
    converted = drill.read_recovery_drill(path)["kinds"]["backup_restore"]
    assert converted["last_passed_at"] is None
    assert converted["last_attempt"]["reason"] == "legacy_evidence"
    assert converted["last_attempt"]["result"] == "restored_unverified"
    path.write_text(json.dumps(document(FAILED, FIRST, version=1)))
    converted = drill.read_recovery_drill(path)["kinds"]["backup_restore"]
    assert converted == {"last_attempt": FAILED, "last_passed_at": None}
    drill.record_drill(tmp_path, "backup_restore", FAILED)
    assert json.loads(path.read_text()) == document(FAILED, None)


def test_active_marker_then_unverified_preserves_verified_time(tmp_path):
    path = tmp_path / drill.DRILL_FILE
    drill.record_drill(tmp_path, "backup_restore", PASSED)
    drill.mark_drill_active(tmp_path, SECOND)
    marker = tmp_path / drill.ACTIVE_FILE
    assert stat.S_IMODE(marker.stat().st_mode) == 0o644
    assert json.loads(marker.read_text()) == {
        "schema_version": 1,
        "kind": "backup_restore",
        "started_at": SECOND,
    }
    assert drill.read_recovery_drill(path) == {
        "status": "in_progress",
        "kinds": document()["kinds"],
    }
    unverified = FAILED | {"result": "restored_unverified", "reason": "inventory_missing"}
    drill.record_drill(tmp_path, "backup_restore", unverified)
    drill.record_drill(tmp_path, "backup_restore", unverified)
    drill.clear_drill_active(tmp_path)
    assert json.loads(path.read_text()) == document(unverified)


def test_dangling_marker_cannot_display_previous_pass(tmp_path):
    drill.record_drill(tmp_path, "backup_restore", PASSED)
    (tmp_path / drill.ACTIVE_FILE).symlink_to(tmp_path / "absent")
    assert drill.read_recovery_drill(tmp_path / drill.DRILL_FILE)["status"] == "invalid"
