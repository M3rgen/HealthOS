"""A branch Git reserves for an operation in progress is never moved by the builder or transfer.

The seventh review paused a conflicting rebase of github-main in a linked worktree: the
porcelain `branch` line disappears (the worktree is detached), both guards allowed the move, and
`rebase --abort` then put github-main back at the old commit. A bisect that checked out a
midpoint escaped too. Git itself refuses `git branch -f` for such a branch ("used by worktree"),
reading the rebase head-name (merge and apply backends), the pending update-refs of a rebase and
BISECT_START of each worktree. No read-only Git command reports this (`worktree list
--porcelain` says `detached`, `%(worktreepath)` is empty), so the programs read those same files
from each worktree's own Git directory; these tests use `git branch -f` as Git's cross-check that
the fixture state is one Git considers reserved.

Matrix: builder and transfer x main and linked worktree x paused rebase (merge, apply), a rebase
whose update-refs name the branch, a bisect detached at a midpoint, an attached bisect x the files
and the reftable ref backends.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from support.exact_refs import REAL_GIT, exact_ref
from support.refusals import refused
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import Builder, S, Transfer, ledger_files
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import xw as xw

IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
OPERATIONS = ("rebase-merge", "rebase-apply", "update-refs", "bisect-detached", "bisect-attached")


# The fixture's environment (its own HOME and settings), never the account's own Git config.
ENV: dict[str, str] = {}


def git(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [REAL_GIT, *IDENTITY, *args], cwd=path, env=ENV, capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr}")
    return result


def out(path: Path, *args: str) -> str:
    return git(path, *args).stdout.strip()


def commit_with(repo: Path, parent: str, name: str, text: str) -> str:
    """A commit on `parent` whose tree differs from it only in `name`."""
    index = repo / ".git" / f"index-{S}"
    env = {**ENV, "GIT_INDEX_FILE": str(index)}
    run = lambda *a, i=None: subprocess.run(  # noqa: E731
        [REAL_GIT, *IDENTITY, *a],
        cwd=repo,
        env=env,
        input=i,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    run("read-tree", parent)
    blob = run("hash-object", "-w", "--stdin", i=text)
    run("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    tree = run("write-tree")
    index.unlink()
    return run("commit-tree", tree, "-p", parent, "-m", f"{S} {name}")


def migrate(repo: Path, backend: str) -> None:
    if backend == "reftable":
        if git(repo, "refs", "migrate", "--ref-format=reftable", check=False).returncode != 0:
            pytest.skip("this Git cannot migrate a repository to the reftable backend")
        assert out(repo, "rev-parse", "--show-ref-format") == "reftable"


def hold(repo: Path, where: Path, operation: str) -> None:
    """Start `operation` on github-main in the worktree at `where`, leaving it in progress."""
    tip = out(repo, "rev-parse", "refs/heads/github-main")
    base = out(repo, "rev-parse", f"{tip}^")
    changed = out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", tip).splitlines()[0]
    onto = commit_with(repo, base, changed, f"{S} conflicting\n")  # conflicts with the tip
    if operation in ("rebase-merge", "rebase-apply"):
        git(where, "switch", "-q", "github-main")
        backend = ["--apply"] if operation == "rebase-apply" else []
        paused = git(where, "rebase", *backend, onto, check=False)
        assert paused.returncode != 0, "the rebase must stop on its conflict"
    elif operation == "update-refs":
        top = commit_with(repo, tip, f"{S}-top.txt", "top\n")
        git(where, "switch", "-q", "-c", f"{S}-top", top)
        editor = "sed -i.bak -e 1s/^pick/edit/"
        git(where, "-c", f"sequence.editor={editor}", "rebase", "-i", "--update-refs", base)
        assert "refs/heads/github-main" in (gitdir(where) / "rebase-merge/update-refs").read_text()
    elif operation == "bisect-detached":
        git(where, "switch", "-q", "github-main")
        git(where, "bisect", "start")
        git(where, "switch", "-q", "--detach", base)  # the midpoint it checked out
    else:  # bisect-attached
        git(where, "switch", "-q", "github-main")
        git(where, "bisect", "start")


def gitdir(where: Path) -> Path:
    return Path(out(where, "rev-parse", "--absolute-git-dir"))


def reserved_by_git(repo: Path) -> None:
    """Git's own answer: it refuses to move the branch (to the ID it already holds)."""
    tip = out(repo, "rev-parse", "refs/heads/github-main")
    answer = git(repo, "branch", "-f", "github-main", tip, check=False)
    assert answer.returncode != 0 and "used by worktree" in answer.stderr, answer.stderr


def tools(repo: Path, tmp: Path) -> Path:
    """The program files outside the worktree, for a run whose main worktree changes branch."""
    copy = tmp / "tools"
    shutil.copytree(repo / "scripts", copy / "scripts")
    return copy / "scripts"


def expected_code(operation: str) -> str:
    return "branch-checked-out" if operation == "bisect-attached" else "branch-in-use"


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("linked", [False, True], ids=["main", "linked"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_builder_refuses_a_branch_held_by_an_operation(
    bw: Builder, operation: str, linked: bool, backend: str
) -> None:
    repo = bw.repo.path
    ENV.clear()
    ENV.update(bw.repo.env)
    migrate(repo, backend)
    # The builder's branch needs a change of its own on a parent to conflict with.
    start = out(repo, "rev-parse", "refs/heads/github-main")
    tip = commit_with(repo, start, f"{S}-held.txt", "mine\n")
    git(repo, "update-ref", "refs/heads/github-main", tip, start)
    scripts = tools(repo, bw.tmp)
    where = repo
    if linked:
        where = bw.tmp / "held"
        git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    hold(repo, where, operation)
    reserved_by_git(repo)
    ledger = ledger_files(bw.repo)
    result = subprocess.run(
        ["bash", str(scripts / "github_snapshot.sh"), "--override", f"notes/{S}.txt=main"],
        cwd=repo,
        env={**bw.repo.env, **bw.env},
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert refused(result, "github_snapshot", expected_code(operation), status=2)
    assert exact_ref(repo, "github-main") == tip
    assert ledger_files(bw.repo) == ledger  # refused before issuance


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("linked", [False, True], ids=["main", "linked"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_transfer_refuses_a_branch_held_by_an_operation(
    xw: Transfer, operation: str, linked: bool, backend: str
) -> None:
    repo = xw.publisher.path
    xw.staged()
    ENV.clear()
    ENV.update(xw.publisher.env)
    migrate(repo, backend)
    scripts = tools(repo, xw.tmp)
    if not linked:
        # The publishing clone keeps its programs untracked; they run from the copy, and the
        # main worktree must be free to check out github-main.
        shutil.rmtree(repo / "scripts")
    where = repo
    if linked:
        where = xw.tmp / "held"
        git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    hold(repo, where, operation)
    reserved_by_git(repo)
    result = subprocess.run(
        [
            "python3",
            "-I",
            str(scripts / "github_snapshot_transfer.py"),
            "receive",
            "--published",
            xw.published,
            "--dir",
            str(xw.directory),
        ],
        cwd=repo,
        env=xw.publisher.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert refused(result, "github_snapshot_transfer", expected_code(operation), status=1)
    assert exact_ref(repo, "github-main") == xw.published


def unreadable_state(repo: Path) -> Path:
    """A linked worktree whose rebase state names some branch but cannot be read."""
    held = repo.parent / f"{repo.name}-held"
    git(repo, "worktree", "add", "-q", "--detach", str(held), "github-main")
    state = gitdir(held) / "rebase-merge"
    state.mkdir()
    (state / "head-name").write_text("refs/heads/elsewhere\n")
    (state / "head-name").chmod(0)
    return state / "head-name"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
def test_the_builder_refuses_unreadable_operation_state(bw: Builder) -> None:
    ENV.clear()
    ENV.update(bw.repo.env)
    head_name = unreadable_state(bw.repo.path)
    try:
        result = bw.run()
    finally:
        head_name.chmod(0o600)
    assert refused(result, "github_snapshot", "worktree-state-unreadable", status=2)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
def test_the_transfer_refuses_unreadable_operation_state(xw: Transfer) -> None:
    xw.staged()
    ENV.clear()
    ENV.update(xw.publisher.env)
    head_name = unreadable_state(xw.publisher.path)
    try:
        result = xw.receive()
    finally:
        head_name.chmod(0o600)
    assert refused(result, "github_snapshot_transfer", "worktree-state-unreadable", status=1)
