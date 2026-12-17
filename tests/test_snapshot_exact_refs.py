"""The builder and the transfer script read and write the exact raw branch ref, nothing resolved.

The fifth review found that both programs read `github-main` (and the builder its snapshot
branch) through commit resolution: a ref whose commit object was momentarily unavailable read as
absent, so a completed move was called "unchanged"; a deleted branch read as "a commit"; a tag
literally named `refs/heads/github-main` stood in for an absent branch; a symbolic branch moved
its target. And a builder no-op trusted the branch it had read before the lock. Each case is run
here as the review ran it; every expectation reads the exact raw ref with the real Git.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from support.exact_refs import REAL_GIT, exact_ref, hide_object_shim
from support.refusals import printed_states, refused
from support.snapshot_receipts import store_path
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import Builder, Hook, S, Tool, Transfer, fault, ledger_files, tag_line
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import hw as hw
from test_snapshot_refusals import tw as tw
from test_snapshot_refusals import xw as xw


def real(path: Path, *args: str) -> str:
    return subprocess.run(
        [REAL_GIT, *args], cwd=path, capture_output=True, text=True, check=True
    ).stdout.strip()


def wait_for(path: Path) -> None:
    for _ in range(300):
        if path.exists():
            return
        time.sleep(0.1)
    raise AssertionError(f"{path.name} did not appear")


def started(command: list[str], cwd: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def terminated(process: subprocess.Popen[str], ready: Path) -> subprocess.CompletedProcess[str]:
    wait_for(ready)
    os.killpg(process.pid, signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=60)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def restore(hidden: Path, repo: Path) -> None:
    """Put the hidden objects back (loose files and packs) so the fixture can be read again."""
    objects = Path(real(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    for path in (hidden / "packs").glob("pack-*"):
        path.rename(objects / "pack" / path.name)
    for path in hidden.glob("*"):
        if path.is_file():
            (objects / path.name[:2]).mkdir(exist_ok=True)
            path.rename(objects / path.name[:2] / path.name[2:])


# --- the transfer script ------------------------------------------------------------------------


def publisher_git(w: Transfer, body: str) -> None:
    (Path(w.publisher.env["HOME"]) / "bin/git").write_text(body)
    (Path(w.publisher.env["HOME"]) / "bin/git").chmod(0o755)


def receive_command(w: Transfer, *how: str) -> list[str]:
    script = str(w.publisher.path / "scripts/github_snapshot_transfer.py")
    return ["python3", "-I", script, "receive", *how, "--dir", str(w.directory)]


def initial_handoff(w: Transfer) -> str:
    """A builder whose snapshot branch starts at a new root, staged with --initial; the
    publishing clone without github-main. Returns the root snapshot's ID."""
    real(w.builder.path, "update-ref", "-d", "refs/heads/github-main")
    built = w.builder.run("github_snapshot.sh", "--initial-root", "--no-extensions")
    assert built.returncode == 0, built.stderr
    tip = exact_ref(w.builder.path, "github-main")
    staged = w.run(w.builder, "stage", "--initial", "--dir", str(w.directory))
    assert staged.returncode == 0, staged.stderr
    real(w.publisher.path, "update-ref", "-d", "refs/heads/github-main")
    return tip


@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
def test_a_moved_branch_whose_object_is_unavailable_is_still_the_tip(
    xw: Transfer, initial: bool
) -> None:
    tip = initial_handoff(xw) if initial else (xw.staged(), xw.new[-1])[1]
    hidden = xw.tmp / "hidden"
    publisher_git(xw, hide_object_shim(REAL_GIT, hidden))
    how = ("--initial",) if initial else ("--published", xw.published)
    result = subprocess.run(
        receive_command(xw, *how),
        cwd=xw.publisher.path,
        env=xw.publisher.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert exact_ref(xw.publisher.path, "github-main") == tip
    assert result.returncode == 0, result.stderr
    assert "unchanged" not in result.stderr


@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
def test_an_interrupted_move_whose_object_is_unavailable_reports_the_tip(
    xw: Transfer, initial: bool
) -> None:
    tip = initial_handoff(xw) if initial else (xw.staged(), xw.new[-1])[1]
    ready = xw.tmp / "ready"
    publisher_git(xw, hide_object_shim(REAL_GIT, xw.tmp / "hidden", ready))
    how = ("--initial",) if initial else ("--published", xw.published)
    result = terminated(
        started(receive_command(xw, *how), xw.publisher.path, xw.publisher.env), ready
    )
    assert exact_ref(xw.publisher.path, "github-main") == tip
    assert refused(result, "github_snapshot_transfer", "interrupted", status=1)
    assert printed_states("github_snapshot_transfer", result.stderr) == ["branch-at-tip"]


def test_a_deleted_github_main_is_reported_absent(xw: Transfer) -> None:
    xw.staged()
    publisher_git(
        xw,
        f'#!/bin/sh\nif [ "$1" = update-ref ]; then "{REAL_GIT}" update-ref -d '
        f'refs/heads/github-main; exit 1; fi\nexec "{REAL_GIT}" "$@"\n',
    )
    result = xw.receive()
    assert exact_ref(xw.publisher.path, "github-main") == "absent"
    assert refused(result, "github_snapshot_transfer", "update-unconfirmed", status=1)
    assert printed_states("github_snapshot_transfer", result.stderr) == ["branch-absent"]


def test_a_symbolic_github_main_is_refused_and_its_target_never_moves(xw: Transfer) -> None:
    xw.staged()
    real(xw.publisher.path, "update-ref", "refs/heads/other", xw.published)
    real(xw.publisher.path, "update-ref", "-d", "refs/heads/github-main")
    real(xw.publisher.path, "symbolic-ref", "refs/heads/github-main", "refs/heads/other")
    result = xw.receive()
    assert refused(result, "github_snapshot_transfer", "branch-symbolic", status=1)
    assert exact_ref(xw.publisher.path, "other") == xw.published
    assert exact_ref(xw.publisher.path, "github-main") == "symbolic"


def test_an_unborn_symbolic_github_main_is_refused_for_a_first_snapshot(xw: Transfer) -> None:
    initial_handoff(xw)
    real(xw.publisher.path, "symbolic-ref", "refs/heads/github-main", "refs/heads/nowhere")
    result = subprocess.run(
        receive_command(xw, "--initial"),
        cwd=xw.publisher.path,
        env=xw.publisher.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert refused(result, "github_snapshot_transfer", "branch-symbolic", status=1)
    assert exact_ref(xw.publisher.path, "nowhere") == "absent"


def test_a_tag_named_like_the_branch_does_not_stand_in_for_it(xw: Transfer) -> None:
    tip = initial_handoff(xw)
    # A commit the publishing clone has, tagged with the branch's full name.
    real(xw.publisher.path, "update-ref", "refs/tags/refs/heads/github-main", xw.published)
    result = subprocess.run(
        receive_command(xw, "--initial"),
        cwd=xw.publisher.path,
        env=xw.publisher.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == tip
    tag = real(xw.publisher.path, "rev-parse", "refs/tags/refs/heads/github-main")
    assert tag == xw.published


def test_a_packed_github_main_is_read_and_moved_exactly(xw: Transfer) -> None:
    xw.staged()
    real(xw.publisher.path, "pack-refs", "--all")
    result = xw.receive()
    assert result.returncode == 0, result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
def test_an_unreadable_ledger_receipt_is_not_called_missing(xw: Transfer) -> None:
    store_path(xw.builder, xw.new[-1]).chmod(0)
    try:
        result = xw.stage()
    finally:
        store_path(xw.builder, xw.new[-1]).chmod(0o600)
    assert refused(
        result, "github_snapshot_transfer", "ledger-receipt-unreadable", status=1, numbers=[1]
    )


def test_an_observer_that_fails_unexpectedly_reports_unknown() -> None:
    from scripts import github_snapshot_transfer as transfer

    def broken() -> str:
        raise RuntimeError("observer")

    saved = transfer.OBSERVE
    try:
        transfer.OBSERVE = (broken, "branch-unknown")
        assert transfer.observed_state() == "; " + transfer.STATES["branch-unknown"]
    finally:
        transfer.OBSERVE = saved


# --- the builder --------------------------------------------------------------------------------


def builder_shim(w: Builder, body: str) -> None:
    (w.home / "bin/git").write_text(body)
    (w.home / "bin/git").chmod(0o755)


def build_command(w: Builder, *args: str) -> list[str]:
    return ["bash", str(w.repo.path / w.script), *args]


@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
def test_a_build_whose_new_commit_is_unavailable_after_the_move_is_done(
    bw: Builder, initial: bool
) -> None:
    branch = f"{S}-root" if initial else "github-main"
    before = exact_ref(bw.repo.path, branch)
    ledger = ledger_files(bw.repo)
    builder_shim(bw, hide_object_shim(REAL_GIT, bw.tmp / "hidden"))
    args = ("--initial-root", "--branch", branch) if initial else ()
    result = bw.run(*args)
    after = exact_ref(bw.repo.path, branch)
    assert after != before
    assert [Path(name).stem for name in set(ledger_files(bw.repo)) - set(ledger)] == [after]
    assert result.returncode == 0, result.stderr
    assert "where this build found it" not in result.stderr


@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
def test_an_interrupted_build_whose_new_commit_is_unavailable_reports_the_new_commit(
    bw: Builder, initial: bool
) -> None:
    branch = f"{S}-root" if initial else "github-main"
    before = exact_ref(bw.repo.path, branch)
    ledger = ledger_files(bw.repo)
    ready = bw.tmp / "ready"
    builder_shim(bw, hide_object_shim(REAL_GIT, bw.tmp / "hidden", ready))
    args = ("--initial-root", "--branch", branch) if initial else ()
    env = {**bw.repo.env, **bw.env}
    command = build_command(bw, *args, "--override", f"notes/{S}.txt=main")
    result = terminated(started(command, bw.repo.path, env), ready)
    after = exact_ref(bw.repo.path, branch)
    assert after != before
    assert [Path(name).stem for name in set(ledger_files(bw.repo)) - set(ledger)] == [after]
    assert refused(result, "github_snapshot", "interrupted", status=2)
    assert printed_states("github_snapshot", result.stderr)[0] == "branch-at-new"


def test_a_deleted_snapshot_branch_is_reported_absent(bw: Builder) -> None:
    builder_shim(
        bw,
        f'#!/bin/sh\nif [ "$1" = update-ref ]; then "{REAL_GIT}" update-ref -d '
        f'refs/heads/github-main; exit 1; fi\nexec "{REAL_GIT}" "$@"\n',
    )
    result = bw.run()
    assert exact_ref(bw.repo.path, "github-main") == "absent"
    assert refused(result, "github_snapshot", "branch-moved", status=2)
    assert printed_states("github_snapshot", result.stderr) == ["branch-absent", "ledger-changed"]


def test_a_symbolic_snapshot_branch_is_refused_and_its_target_never_moves(bw: Builder) -> None:
    target = exact_ref(bw.repo.path, "github-main")
    real(bw.repo.path, "update-ref", "refs/heads/other", target)
    real(bw.repo.path, "update-ref", "-d", "refs/heads/github-main")
    real(bw.repo.path, "symbolic-ref", "refs/heads/github-main", "refs/heads/other")
    ledger = ledger_files(bw.repo)
    result = bw.run()
    assert refused(result, "github_snapshot", "branch-symbolic", status=2)
    assert exact_ref(bw.repo.path, "other") == target
    assert ledger_files(bw.repo) == ledger


def test_an_unborn_symbolic_branch_is_refused_for_a_new_root(bw: Builder) -> None:
    real(bw.repo.path, "symbolic-ref", f"refs/heads/{S}-root", "refs/heads/nowhere")
    result = bw.run("--initial-root", "--branch", f"{S}-root")
    assert refused(result, "github_snapshot", "branch-symbolic", status=2)
    assert exact_ref(bw.repo.path, "nowhere") == "absent"


def test_a_tag_named_like_the_absent_branch_is_not_built_on(bw: Builder) -> None:
    target = exact_ref(bw.repo.path, "github-main")
    real(bw.repo.path, "update-ref", "refs/tags/refs/heads/github-main", target)
    real(bw.repo.path, "update-ref", "-d", "refs/heads/github-main")
    ledger = ledger_files(bw.repo)
    result = bw.run()
    assert refused(result, "github_snapshot", "unknown-branch", status=2)
    assert exact_ref(bw.repo.path, "github-main") == "absent"
    assert ledger_files(bw.repo) == ledger  # no receipt for a commit on the tag


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
def test_a_no_op_rechecks_the_exact_branch_before_saying_so(bw: Builder, dry_run: bool) -> None:
    first = bw.run()
    assert first.returncode == 0, first.stderr
    snapshot = exact_ref(bw.repo.path, "github-main")
    other = real(bw.repo.path, "commit-tree", "main^{tree}", "-p", snapshot, "-m", "other tree")
    builder_shim(
        bw,
        f'#!/bin/sh\nif [ "$1 $2" = "diff --stat" ]; then "{REAL_GIT}" update-ref '
        f'refs/heads/github-main {other}; fi\nexec "{REAL_GIT}" "$@"\n',
    )
    result = bw.run(*(("--dry-run",) if dry_run else ()))
    assert exact_ref(bw.repo.path, "github-main") == other
    assert "already has this tree" not in result.stdout
    assert refused(result, "github_snapshot", "branch-moved", status=2)


def test_a_signal_during_cleanup_after_a_refusal_changes_nothing(bw: Builder) -> None:
    ready = bw.tmp / "ready"
    rm = bw.home / "bin/rm"
    rm.write_text(
        f'#!/bin/sh\ncase "$*" in *github-snapshot.*) touch "{ready}"; sleep 30 ;; esac\n'
        'exec /bin/rm "$@"\n'
    )
    rm.chmod(0o755)
    bw.repo.commit(f"{S} data", {f"exports/{S}.csv": "a,1\n"})
    env = {**bw.repo.env, **bw.env}
    command = build_command(bw, "--override", f"notes/{S}.txt=main")
    result = terminated(started(command, bw.repo.path, env), ready)
    assert refused(result, "github_snapshot", "data-files", status=1)


# --- the receipt tool and the hook -------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
def test_an_unreadable_identical_record_is_not_called_different(tw: Tool) -> None:
    stored = tw.store(tw.oids[-1])
    copy = tw.tmp / "copy.json"
    copy.write_bytes(stored.read_bytes())
    stored.chmod(0)
    try:
        result = tw.run("import", str(copy))
    finally:
        stored.chmod(0o600)
    assert refused(result, "github_snapshot_receipt", "record-unconfirmed", status=1)


def test_a_wrong_ci_tree_is_not_called_a_missing_receipt(hw: Hook) -> None:
    update, oid = hw.snapshot()
    common = Path(real(hw.repo.path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "healthos-ci-gate" / oid).write_text(f"tree {'1' * 40}\n")
    result = hw.push(update)
    assert refused(result, "pre-push", "ci-receipt-mismatch", status=1, numbers=[1])


def test_a_failed_ancestry_read_is_not_called_off_branch(hw: Hook) -> None:
    _, oid = hw.snapshot("9.0.0")
    fault(hw.home, "* merge-base --is-ancestor *", 128)
    result = hw.push(tag_line(oid))
    assert refused(result, "pre-push", "tag-ancestry-unreadable", status=1)


# --- the shared readback matrix -----------------------------------------------------------------
# After `update-ref` (which then fails, or is interrupted), the ref is left in each shape the
# helper can read; the refusal must name exactly that shape, and the real ref must be it.

MODES = ("at-start", "at-new", "elsewhere", "absent", "symbolic", "unreadable", "unavailable")


def mode_shim(mode: str, ref: str, other: str, tmp: Path, interrupt: bool) -> str:
    hidden = tmp / "hidden"
    action = {
        "at-start": ":",
        "at-new": f'"{REAL_GIT}" "$@"',
        "elsewhere": f'"{REAL_GIT}" update-ref --no-deref {ref} {other}',
        "absent": f'"{REAL_GIT}" update-ref -d --no-deref {ref}',
        "symbolic": f'"{REAL_GIT}" update-ref -d --no-deref {ref}; '
        f'"{REAL_GIT}" symbolic-ref {ref} refs/heads/{S}-target',
        "unreadable": f'touch "{tmp / "unreadable"}"',
        "unavailable": "",
    }[mode]
    if mode == "unavailable":
        body = hide_object_shim(REAL_GIT, hidden, tmp / "ready" if interrupt else None)
        return body.replace("exit $status", "exit 1")
    end = f'touch "{tmp / "ready"}"; exec sleep 30' if interrupt else "exit 1"
    return (
        f'#!/bin/sh\nif [ "$1" = update-ref ]; then {action}; {end}; fi\n'
        f'if [ -e "{tmp / "unreadable"}" ] && [ "$1" = show-ref ]; then exit 1; fi\n'
        f'exec "{REAL_GIT}" "$@"\n'
    )


def expected_exact(mode: str, start: str, new: str, other: str) -> str:
    return {
        "at-start": start,
        "at-new": new,
        "elsewhere": other,
        "absent": "absent",
        "symbolic": "symbolic",
        "unreadable": start,
        "unavailable": new,
    }[mode]


@pytest.mark.parametrize("interrupt", [False, True], ids=["failed", "interrupted"])
@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
@pytest.mark.parametrize("mode", MODES)
def test_transfer_reports_every_shape_of_github_main_after_a_move(
    xw: Transfer, mode: str, initial: bool, interrupt: bool
) -> None:
    tip = initial_handoff(xw) if initial else (xw.staged(), xw.new[-1])[1]
    start = "absent" if initial else xw.published
    ref = "refs/heads/github-main"
    publisher_git(
        xw, mode_shim(mode, ref, xw.published if initial else xw.new[0], xw.tmp, interrupt)
    )
    how = ("--initial",) if initial else ("--published", xw.published)
    command = receive_command(xw, *how)
    if interrupt:
        result = terminated(started(command, xw.publisher.path, xw.publisher.env), xw.tmp / "ready")
    else:
        result = subprocess.run(
            command,
            cwd=xw.publisher.path,
            env=xw.publisher.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    other = xw.published if initial else xw.new[0]
    assert exact_ref(xw.publisher.path, "github-main") == expected_exact(mode, start, tip, other)
    code = "interrupted" if interrupt else "update-unconfirmed"
    assert refused(result, "github_snapshot_transfer", code, status=1)
    state = {
        "at-start": "branch-absent" if initial else "branch-at-start",
        "at-new": "branch-at-tip",
        "elsewhere": "branch-elsewhere",
        "absent": "branch-absent",
        "symbolic": "branch-symbolic",
        "unreadable": "branch-unknown",
        "unavailable": "branch-at-tip",
    }[mode]
    assert printed_states("github_snapshot_transfer", result.stderr) == [state]


@pytest.mark.parametrize("interrupt", [False, True], ids=["failed", "interrupted"])
@pytest.mark.parametrize("initial", [True, False], ids=["initial", "incremental"])
@pytest.mark.parametrize("mode", MODES)
def test_builder_reports_every_shape_of_its_branch_after_a_move(
    bw: Builder, mode: str, initial: bool, interrupt: bool
) -> None:
    branch = f"{S}-root" if initial else "github-main"
    ref = f"refs/heads/{branch}"
    start = exact_ref(bw.repo.path, branch)
    ledger = ledger_files(bw.repo)
    other = real(bw.repo.path, "rev-parse", "main")
    builder_shim(bw, mode_shim(mode, ref, other, bw.tmp, interrupt))
    args = ("--initial-root", "--branch", branch) if initial else ()
    command = build_command(bw, *args, "--override", f"notes/{S}.txt=main")
    env = {**bw.repo.env, **bw.env}
    if interrupt:
        result = terminated(started(command, bw.repo.path, env), bw.tmp / "ready")
    else:
        result = subprocess.run(
            command,
            cwd=bw.repo.path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    states = printed_states("github_snapshot", result.stderr)
    now = exact_ref(bw.repo.path, branch)
    # The commit this build issued: the one new record in its ledger, named by the commit's ID.
    added = [Path(name).stem for name in set(ledger_files(bw.repo)) - set(ledger)]
    assert len(added) == 1, added
    assert now == expected_exact(mode, start, added[0], other)
    code = "interrupted" if interrupt else ("branch-appeared" if initial else "branch-moved")
    assert refused(result, "github_snapshot", code, status=2)
    state = {
        "at-start": "branch-absent" if initial else "branch-at-start",
        "at-new": "branch-at-new",
        "elsewhere": "branch-elsewhere",
        "absent": "branch-absent",
        "symbolic": "branch-symbolic",
        "unreadable": "branch-unknown",
        "unavailable": "branch-at-new",
    }[mode]
    assert states == [state, "ledger-changed"]
