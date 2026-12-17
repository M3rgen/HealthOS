"""The sixth review's races, run as the review ran them, before publication is enabled.

1. The builder moved a checked-out snapshot branch with `merge --ff-only` in its worktree,
   after checking only that worktree's HEAD: switching the worktree to another branch at the
   same commit made the merge advance the other branch (and ran a configured post-merge hook).
   Now any build whose snapshot branch is checked out is refused before issuance.
2. The ref readers combined three probes; a change between them (direct, then symbolic to the
   same ID) was reported as the starting ID. Now the ID and the symbolic target come from one
   exact-name row. A late symbolic ref before the write is replaced by a direct ref
   (`--no-deref` does not require a direct old ref); exclusive use of the clone is the stated
   requirement and the read-back is the final word: that outcome is pinned here.
3. A failed ancestry check or an empty count was read as a negative answer.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from support.exact_refs import REAL_GIT, exact_ref
from support.refusals import printed_states, refused
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import Builder, Hook, S, Transfer, fault, ledger_files, tag_line
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import hw as hw
from test_snapshot_refusals import xw as xw


def real(path: Path, *args: str) -> str:
    return subprocess.run(
        [REAL_GIT, *args], cwd=path, capture_output=True, text=True, check=True
    ).stdout.strip()


def shim(home: Path, body: str) -> None:
    (home / "bin/git").write_text(f'#!/bin/sh\n{body}\nexec "{REAL_GIT}" "$@"\n')
    (home / "bin/git").chmod(0o755)


# --- 1. a checked-out snapshot branch -----------------------------------------------------------


def test_a_checked_out_snapshot_branch_is_refused_before_issuance(bw: Builder) -> None:
    """Review 6: the worktree switched to another branch at the same commit before the merge."""
    start = exact_ref(bw.repo.path, "github-main")
    real(bw.repo.path, "branch", f"{S}-other", start)
    worktree = bw.tmp / "checked-out"
    real(bw.repo.path, "worktree", "add", "-q", str(worktree), "github-main")
    hooks = bw.tmp / "hooks"
    hooks.mkdir()
    (hooks / "post-merge").write_text(f'#!/bin/sh\ntouch "{bw.tmp / "post-merge-ran"}"\n')
    (hooks / "post-merge").chmod(0o755)
    real(bw.repo.path, "config", "core.hooksPath", str(hooks))
    shim(
        bw.home,
        f'if [ "$1 $3" = "-C merge" ]; then "{REAL_GIT}" -C "$2" switch -q {S}-other; fi',
    )
    ledger = ledger_files(bw.repo)
    result = bw.run()
    assert exact_ref(bw.repo.path, f"{S}-other") == start  # the other branch never moves
    assert exact_ref(bw.repo.path, "github-main") == start
    assert not (bw.tmp / "post-merge-ran").exists()
    assert refused(result, "github_snapshot", "branch-checked-out", status=2)
    assert ledger_files(bw.repo) == ledger  # refused before issuance: no receipt


# --- 2. a change between the probes of one read -------------------------------------------------


def switch_to_symbolic(after: str, ref: str, target: str, nth: int = 1) -> str:
    """A shim body: after the real `git <after> ... <ref>` answers for the `nth` time, `ref`
    becomes a symbolic ref to `target`, created then at the same ID, once."""
    count = "$HOME/probe-count"
    once = "$HOME/switched"
    return (
        f'if [ "$1" = {after} ] && [ ! -e "{once}" ]; then\n'
        f'  for argument do [ "$argument" = {ref} ] && found=1; done\n'
        '  if [ -n "$found" ]; then\n'
        f'    echo x >> "{count}"\n'
        f'    if [ "$(wc -l < "{count}")" -eq {nth} ]; then\n'
        f'      "{REAL_GIT}" "$@"; status=$?\n'
        f'      "{REAL_GIT}" update-ref {target} "$("{REAL_GIT}" rev-parse {ref})"\n'
        f'      "{REAL_GIT}" update-ref -d --no-deref {ref}\n'
        f'      "{REAL_GIT}" symbolic-ref {ref} {target}\n'
        f'      touch "{once}"; exit $status\n'
        "    fi\n"
        "  fi\n"
        "fi"
    )


def armed(body: str, marker: str) -> str:
    """Only once `marker` exists (set by the failing update below) does the switch apply."""
    return f'if [ -e "{marker}" ]; then\n{body}\nfi'


def test_transfer_reports_what_one_read_saw_when_the_ref_changes_between_probes(
    xw: Transfer,
) -> None:
    """Review 6: direct at the start, symbolic to the same ID after `symbolic-ref` answered."""
    xw.staged()
    home = Path(xw.publisher.env["HOME"])
    real(xw.publisher.path, "branch", f"{S}-other", xw.published)
    marker = xw.tmp / "update-tried"
    for probe in ("symbolic-ref", "show-ref"):
        (home / "switched").unlink(missing_ok=True)
        (home / "probe-count").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        real(xw.publisher.path, "update-ref", "--no-deref", "refs/heads/github-main", xw.published)
        switch = switch_to_symbolic(probe, "refs/heads/github-main", f"refs/heads/{S}-other", nth=2)
        shim(
            home,
            f'if [ "$1" = update-ref ]; then touch "{marker}"; exit 1; fi\n'
            + armed(switch, str(marker)),
        )
        result = xw.receive()
        assert refused(result, "github_snapshot_transfer", "update-unconfirmed", status=1)
        states = printed_states("github_snapshot_transfer", result.stderr)
        now = exact_ref(xw.publisher.path, "github-main")
        # Whatever the timing, the state named is one the ref really had when it was read, and
        # nothing changes it afterwards: the two agree.
        assert states == (["branch-symbolic"] if now == "symbolic" else ["branch-at-start"])
        assert now in ("symbolic", xw.published)
        assert exact_ref(xw.publisher.path, f"{S}-other") == xw.published
        # The show-ref arm must really switch the ref (a missed injection fails here); the
        # symbolic-ref arm is a control now that no reader asks symbolic-ref about a listed ref.
        if probe == "show-ref":
            assert (home / "switched").exists() and now == "symbolic"


def test_builder_reports_what_one_read_saw_when_the_ref_changes_between_probes(
    bw: Builder,
) -> None:
    start = exact_ref(bw.repo.path, "github-main")
    real(bw.repo.path, "branch", f"{S}-other", start)
    marker = bw.tmp / "update-tried"
    for second, probe in enumerate(("symbolic-ref", "show-ref")):
        (bw.home / "switched").unlink(missing_ok=True)
        (bw.home / "probe-count").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        real(bw.repo.path, "update-ref", "--no-deref", "refs/heads/github-main", start)
        # Each build its own snapshot commit, so each issues a receipt (ledger-changed): two
        # builds within one clock second write identical commit bytes, and the second then
        # reuses the first one's record and leaves the ledger as it was.
        date = f"2026-12-01T00:00:0{second}Z"
        bw.env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        switch = switch_to_symbolic(probe, "refs/heads/github-main", f"refs/heads/{S}-other")
        shim(
            bw.home,
            f'if [ "$1" = update-ref ]; then touch "{marker}"; exit 1; fi\n'
            + armed(switch, str(marker)),
        )
        result = bw.run()
        assert refused(result, "github_snapshot", "branch-moved", status=2)
        states = printed_states("github_snapshot", result.stderr)
        now = exact_ref(bw.repo.path, "github-main")
        expected = "branch-symbolic" if now == "symbolic" else "branch-at-start"
        assert states == [expected, "ledger-changed"]
        assert exact_ref(bw.repo.path, f"{S}-other") == start
        if probe == "show-ref":
            assert (bw.home / "switched").exists() and now == "symbolic"


def test_the_hook_never_approves_a_tag_against_a_symbolic_github_main(hw: Hook) -> None:
    _, oid = hw.snapshot("9.0.0")
    real(hw.repo.path, "branch", f"{S}-other", oid)  # deleted again before each push
    for probe in ("symbolic-ref", "show-ref"):
        (hw.home / "switched").unlink(missing_ok=True)
        (hw.home / "probe-count").unlink(missing_ok=True)
        subprocess.run(  # no private branch exists when the hook collects them
            [REAL_GIT, "update-ref", "-d", f"refs/heads/{S}-other"], cwd=hw.repo.path, check=False
        )
        real(hw.repo.path, "update-ref", "--no-deref", "refs/heads/github-main", oid)
        switch = switch_to_symbolic(probe, "refs/heads/github-main", f"refs/heads/{S}-other")
        wrapper = hw.home / "bin/git"
        body = wrapper.read_text()
        wrapper.write_text(body.replace("#!/bin/sh\n", f"#!/bin/sh\n{switch}\n", 1))
        result = hw.push(tag_line(oid))
        wrapper.write_text(body)
        now = exact_ref(hw.repo.path, "github-main")
        if result.returncode == 0:
            assert now == oid  # approved only against a direct github-main
        else:
            assert refused(result, "pre-push", "tag-ancestry-unreadable", status=1)
            assert now == "symbolic"
        if probe == "show-ref":
            assert (hw.home / "switched").exists() and now == "symbolic"


def test_a_late_symbolic_ref_before_the_write_ends_as_the_read_back_says(xw: Transfer) -> None:
    """`--no-deref` replaces a symbolic ref that resolves to the expected ID with a direct ref;
    its target never moves, and the read-back (one row: ID and symbolic target) decides. Two
    writers in one clone are excluded by the stated requirement of exclusive use."""
    xw.staged()
    real(xw.publisher.path, "branch", f"{S}-other", xw.published)
    shim(
        Path(xw.publisher.env["HOME"]),
        f'if [ "$1" = update-ref ]; then "{REAL_GIT}" update-ref -d --no-deref '
        f'refs/heads/github-main; "{REAL_GIT}" symbolic-ref refs/heads/github-main '
        f"refs/heads/{S}-other; fi",
    )
    result = xw.receive()
    assert result.returncode == 0, result.stderr
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]  # direct, read back
    assert exact_ref(xw.publisher.path, f"{S}-other") == xw.published  # the target never moved


# --- 3. errors are not negative answers ---------------------------------------------------------


def test_a_failed_ancestry_check_is_not_called_not_descendant(xw: Transfer) -> None:
    fault(Path(xw.builder.env["HOME"]), "* merge-base --is-ancestor *", 128)
    result = xw.stage()
    assert refused(result, "github_snapshot_transfer", "git-failed", status=1)


def test_an_empty_count_is_not_called_nothing_new(xw: Transfer) -> None:
    shim(
        Path(xw.builder.env["HOME"]),
        'if [ "$1 $2" = "rev-list --count" ]; then exit 0; fi',
    )
    result = xw.stage()
    assert refused(result, "github_snapshot_transfer", "git-failed", status=1)
