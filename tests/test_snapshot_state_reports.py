"""What the publication programs say about state must be what they observed.

The fourth review found two programs reporting "unchanged" while the branch had moved: the
transfer script when Git wrote a non-UTF-8 warning after a successful `update-ref`, and the
builder when its report could not be printed after the move. It also found a receipt-tool
interruption that printed a traceback instead of a refusal, and cleanup failures that replaced
the reason. Each case is driven here as the review ran it.

Every statement of state in a refusal (the snapshot branch, github-main, the receipt ledger or
store, the transfer directory) is printed only from what the program read back at that moment;
these tests check the line against the real state.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest
from support.exact_refs import exact_ref
from support.refusals import refused, state_phrases
from test_branch_scripts import Repo
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import (
    REAL_GIT,
    Builder,
    S,
    Tool,
    Transfer,
    no_sentinel,
    x_publisher_git,
)
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import tw as tw
from test_snapshot_refusals import xw as xw


def named_diagnostic(repo: Repo, stderr: str) -> str:
    """The text of the diagnostic file this run's last line names (one file, this run only)."""
    found = re.findall(r"\[details: (healthos-[a-z-]+-diagnostics/[^\]]+)\]", stderr)
    assert found, stderr
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return (common / found[-1]).read_text(encoding="utf-8")


# --- class 1: the transfer script ---------------------------------------------------------------


def test_a_non_utf8_git_warning_after_a_successful_move_is_a_success(xw: Transfer) -> None:
    """Review 4: `update-ref` moved the branch, then Git wrote byte 0xff on stderr."""
    xw.staged()
    x_publisher_git(
        '[ "$1" = update-ref ] && { "$REAL" "$@"; s=$?; printf "\\377 warning\\n" >&2; exit $s; }'
    )(xw)
    result = xw.receive()
    assert result.returncode == 0, result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]
    assert "unchanged" not in result.stderr and "refused" not in result.stderr


def test_a_failed_status_after_the_move_reports_the_tip_not_unchanged(xw: Transfer) -> None:
    """`update-ref` moved the branch, then exited 1 with a non-UTF-8 warning."""
    xw.staged()
    x_publisher_git(
        '[ "$1" = update-ref ] && { "$REAL" "$@"; printf "\\377 warning\\n" >&2; exit 1; }'
    )(xw)
    result = xw.receive()
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]
    assert refused(result, "github_snapshot_transfer", "update-unconfirmed", status=1)
    assert (
        result.stderr.rstrip("\n").endswith(
            "; " + state_phrases("github_snapshot_transfer")["branch-at-tip"]
        )
        or "; " + state_phrases("github_snapshot_transfer")["branch-at-tip"] in result.stderr
    )
    assert "unchanged" not in result.stderr


def test_non_utf8_stdout_where_content_matters_is_a_refusal(xw: Transfer) -> None:
    xw.staged()
    x_publisher_git('[ "$1" = worktree ] && { printf "\\377\\n"; exit 0; }')(xw)
    result = xw.receive()
    assert refused(result, "github_snapshot_transfer", "git-failed", status=1)
    assert state_phrases("github_snapshot_transfer")["branch-at-start"] in result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == xw.published


# --- class 1: the builder ----------------------------------------------------------------------


def unwritable_stdout(bw: Builder, *args: str) -> subprocess.CompletedProcess[str]:
    """The builder with a stdout it cannot write to (a read-only descriptor)."""
    target = bw.tmp / "read-only-stdout"
    target.write_text("")
    descriptor = os.open(target, os.O_RDONLY)
    try:
        process = subprocess.run(
            ["bash", str(bw.repo.path / bw.script), *args],
            cwd=bw.repo.path,
            env={**bw.repo.env, **bw.env},
            stdout=descriptor,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=120,
        )
    finally:
        os.close(descriptor)
    return subprocess.CompletedProcess(process.args, process.returncode, "", process.stderr)


def test_a_report_failure_after_the_builder_moved_the_branch_is_not_called_nothing_moved(
    bw: Builder,
) -> None:
    before = exact_ref(bw.repo.path, "github-main")
    result = unwritable_stdout(bw, "--override", f"notes/{S}.txt=main")
    after = exact_ref(bw.repo.path, "github-main")
    assert after != before
    assert bw.repo.git("rev-parse", "github-main^") == before
    assert result.returncode == 3, result.stderr
    assert "refused" not in result.stderr and "nothing moved" not in result.stderr
    no_sentinel(result)


def test_a_dry_run_report_failure_is_exit_3_too(bw: Builder) -> None:
    before = exact_ref(bw.repo.path, "github-main")
    result = unwritable_stdout(bw, "--dry-run", "--override", f"notes/{S}.txt=main")
    assert result.returncode == 3, result.stderr
    assert "refused" not in result.stderr
    assert exact_ref(bw.repo.path, "github-main") == before


# --- class 2: interruption ---------------------------------------------------------------------


def wait_for(path: Path, seconds: float = 30) -> None:
    for _ in range(int(seconds * 10)):
        if path.exists():
            return
        time.sleep(0.1)
    raise AssertionError(f"{path.name} did not appear")


def interrupted_result(
    process: subprocess.Popen[str], signal_number: int, group: bool = False
) -> subprocess.CompletedProcess[str]:
    if group:
        os.killpg(process.pid, signal_number)
    else:
        process.send_signal(signal_number)
    stdout, stderr = process.communicate(timeout=60)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


@pytest.mark.parametrize("signal_number", [signal.SIGINT, signal.SIGTERM])
def test_an_interrupted_check_push_prints_one_refusal_line(tw: Tool, signal_number: int) -> None:
    """Review 4: SIGINT while check-push waits on standard input gave a traceback."""
    process = subprocess.Popen(
        ["python3", "-I", str(tw.clone.path / "scripts/github_snapshot_receipt.py"), "check-push"],
        cwd=tw.clone.path,
        env={**tw.clone.env, "FIXTURE_READY": str(tw.tmp / "ready")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_for(tw.tmp / "ready")
    result = interrupted_result(process, signal_number)
    assert "Traceback" not in result.stderr
    assert refused(result, "github_snapshot_receipt", "interrupted", status=1)


def test_an_interrupted_import_reports_the_observed_store(tw: Tool) -> None:
    """The import is stopped while it waits on its trust check; the store did not change."""
    record = tw.record(tw.oids[-1])
    keygen = tw.home / "slow-keygen"
    keygen.write_text(f'#!/bin/sh\ntouch "{tw.tmp / "ready"}"\nexec sleep 30\n')
    keygen.chmod(0o755)
    process = subprocess.Popen(
        [
            "python3",
            "-I",
            str(tw.clone.path / "scripts/github_snapshot_receipt.py"),
            "import",
            str(record),
        ],
        cwd=tw.clone.path,
        env={**tw.clone.env, "FIXTURE_SSH_KEYGEN": str(keygen)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wait_for(tw.tmp / "ready")
    result = interrupted_result(process, signal.SIGINT, group=True)
    assert refused(result, "github_snapshot_receipt", "interrupted", status=1)
    assert state_phrases("github_snapshot_receipt")["store-unchanged"] in result.stderr


def transfer_process(w: Transfer) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            "python3",
            "-I",
            str(w.publisher.path / "scripts/github_snapshot_transfer.py"),
            "receive",
            "--published",
            w.published,
            "--dir",
            str(w.directory),
        ],
        cwd=w.publisher.path,
        env=w.publisher.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def test_a_transfer_interrupted_during_the_move_reports_the_observed_branch(
    xw: Transfer,
) -> None:
    xw.staged()
    ready = xw.tmp / "ready"
    x_publisher_git(
        f'[ "$1" = update-ref ] && {{ "$REAL" "$@"; touch "{ready}"; exec sleep 30; }}'
    )(xw)
    process = transfer_process(xw)
    wait_for(ready)
    result = interrupted_result(process, signal.SIGINT, group=True)
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]
    assert refused(result, "github_snapshot_transfer", "interrupted", status=1)
    assert state_phrases("github_snapshot_transfer")["branch-at-tip"] in result.stderr
    assert "unchanged" not in result.stderr


def test_a_transfer_interrupted_before_the_move_reports_unchanged(xw: Transfer) -> None:
    xw.staged()
    ready = xw.tmp / "ready"
    x_publisher_git(
        f'[ "$1" = bundle ] && [ "$2" = verify ] && {{ touch "{ready}"; exec sleep 30; }}'
    )(xw)
    process = transfer_process(xw)
    wait_for(ready)
    result = interrupted_result(process, signal.SIGTERM, group=True)
    assert refused(result, "github_snapshot_transfer", "interrupted", status=1)
    assert state_phrases("github_snapshot_transfer")["branch-at-start"] in result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == xw.published


def test_a_build_interrupted_during_the_move_reports_the_observed_branch(bw: Builder) -> None:
    before = exact_ref(bw.repo.path, "github-main")
    ready = bw.tmp / "ready"
    (bw.home / "bin/git").write_text(
        f'#!/bin/sh\nif [ "$1" = update-ref ]; then "{REAL_GIT}" "$@"; touch "{ready}"; '
        f'exec sleep 30; fi\nexec "{REAL_GIT}" "$@"\n'
    )
    process = subprocess.Popen(
        ["bash", str(bw.repo.path / bw.script), "--override", f"notes/{S}.txt=main"],
        cwd=bw.repo.path,
        env={**bw.repo.env, **bw.env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wait_for(ready)
    result = interrupted_result(process, signal.SIGTERM, group=True)
    assert bw.repo.git("rev-parse", "github-main^") == before
    assert refused(result, "github_snapshot", "interrupted", status=2)
    phrases = state_phrases("github_snapshot")
    assert phrases["branch-at-new"] in result.stderr
    assert phrases["ledger-changed"] in result.stderr
    assert "nothing moved" not in result.stderr


# --- class 2: cleanup must not replace the reason ----------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a file from a mode 0550 directory")
def test_a_failed_stage_cleanup_keeps_the_primary_reason(xw: Transfer) -> None:
    """The bundle is written, the ledger lacks a receipt, the staged bundle cannot be removed."""
    from support.snapshot_receipts import store_path

    store_path(xw.builder, xw.new[-1]).unlink()  # the first commit staged (newest first)
    x_builder = Path(xw.builder.env["HOME"]) / "bin/git"
    x_builder.write_text(
        f'#!/bin/sh\nif [ "$1" = bundle ] && [ "$2" = create ]; then "{REAL_GIT}" "$@"; s=$?; '
        f'chmod 0550 "{xw.directory}"; exit $s; fi\nexec "{REAL_GIT}" "$@"\n'
    )
    try:
        result = xw.stage()
    finally:
        xw.directory.chmod(0o750)
    assert refused(result, "github_snapshot_transfer", "ledger-receipt-missing", status=1)
    assert state_phrases("github_snapshot_transfer")["directory-not-empty"] in result.stderr
    assert "cleanup:" in named_diagnostic(xw.builder, result.stderr)


def test_a_failed_builder_cleanup_keeps_the_refusal_status(bw: Builder) -> None:
    rm = bw.home / "bin/rm"
    rm.write_text(
        '#!/bin/sh\ncase "$*" in *github-snapshot.*) echo cannot >&2; exit 1 ;; esac\n'
        'exec /bin/rm "$@"\n'
    )
    rm.chmod(0o755)
    result = bw.run("--source", f"{S}-missing")
    assert refused(result, "github_snapshot", "unknown-source", status=2)
    no_sentinel(result)


def test_a_failed_temporary_unlink_keeps_the_install_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import github_snapshot_receipt as receipts

    store = tmp_path / "common"
    repo = receipts.Repository(store, "sha1")
    monkeypatch.setattr(receipts, "private_directory", lambda _repo: tmp_path)

    def link(_source: object, _target: object) -> None:
        raise PermissionError("link refused")

    def unlink(_path: object) -> None:
        raise PermissionError("unlink refused")

    monkeypatch.setattr(receipts.os, "link", link)
    monkeypatch.setattr(receipts.os, "unlink", unlink)
    with pytest.raises(PermissionError, match="link refused"):
        receipts.install(repo, "a" * 40, b"{}")
    assert any("cleanup" in line for line in receipts.CLEANUP)
