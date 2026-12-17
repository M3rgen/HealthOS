"""Every worktree admin record is proven, not taken from an inventory (the eighth review).

1. On a case-insensitive volume the files backend stores `refs/heads/GITHUB-MAIN` and
   `refs/heads/github-main` as one loose ref. A linked worktree switched to `GITHUB-MAIN`, and a
   rebase started there, held github-main under another spelling; both guards compared names
   as written and moved the branch, and `rebase --abort` put it back.
2. `git worktree list --porcelain` exits 0 but leaves a worktree out (its admin `gitdir`
   unreadable) or lists it without its branch (its `HEAD` unreadable); a linked admin renamed
   to `.wt` was skipped by the builder's `*` glob; a dangling `rebase-merge` link was skipped by
   the builder and refused by the transfer.

Now both programs enumerate every admin record themselves (dot names included) and require, for
each, positive evidence: a readable HEAD that is a branch (compared case- and
normalisation-insensitively) or a confirmed detached commit, a readable `gitdir` record for each
linked one, and readable in-progress state made of real directories and regular files.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from support.exact_refs import exact_ref
from support.refusals import refused
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import Builder, S, Transfer, ledger_files
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import xw as xw
from test_snapshot_worktree_state import ENV, commit_with, git, migrate, out


def case_insensitive(folder: Path) -> bool:
    probe = folder / f"{S}-Case-Probe"
    probe.write_text("")
    try:
        return (folder / f"{S}-case-probe").exists()
    finally:
        probe.unlink()


def use_env(env: dict[str, str]) -> None:
    ENV.clear()
    ENV.update(env)


def run_builder(w: Builder) -> subprocess.CompletedProcess[str]:
    return w.run()


def run_transfer(w: Transfer) -> subprocess.CompletedProcess[str]:
    return w.receive()


def conflicting_onto(repo: Path) -> str:
    tip = out(repo, "rev-parse", "refs/heads/github-main")
    base = out(repo, "rev-parse", f"{tip}^")
    changed = out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", tip).splitlines()[0]
    return commit_with(repo, base, changed, f"{S} conflicting\n")


def prepared(program: str, bw: Builder | None, xw: Transfer | None, backend: str) -> Path:
    """The repository whose github-main the program moves, on `backend`, ready to run."""
    if program == "builder":
        assert bw is not None
        repo = bw.repo.path
        use_env(bw.repo.env)
        migrate(repo, backend)
        start = out(repo, "rev-parse", "refs/heads/github-main")
        tip = commit_with(repo, start, f"{S}-held.txt", "mine\n")
        git(repo, "update-ref", "refs/heads/github-main", tip, start)
        return repo
    assert xw is not None
    xw.staged()
    use_env(xw.publisher.env)
    migrate(xw.publisher.path, backend)
    return xw.publisher.path


def run(program: str, bw: Builder | None, xw: Transfer | None) -> subprocess.CompletedProcess[str]:
    return run_builder(bw) if program == "builder" else run_transfer(xw)  # type: ignore[arg-type]


def name(program: str) -> str:
    return "github_snapshot" if program == "builder" else "github_snapshot_transfer"


def status(program: str) -> int:
    return 2 if program == "builder" else 1


def linked_admin(repo: Path, where: Path) -> Path:
    return Path(out(where, "rev-parse", "--absolute-git-dir"))


PROGRAMS = ("builder", "transfer")


@pytest.fixture
def program_fixtures(request: pytest.FixtureRequest) -> tuple[Builder | None, Transfer | None]:
    if request.param == "builder":
        return request.getfixturevalue("bw"), None
    return None, request.getfixturevalue("xw")


# --- 1. a case alias of github-main ------------------------------------------------------------


@pytest.mark.parametrize("paused", [False, True], ids=["attached", "paused-rebase"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_case_alias_of_the_branch_is_refused_and_the_tip_is_what_was_reported(
    program_fixtures: tuple[Builder | None, Transfer | None], paused: bool, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, "files")
    if not case_insensitive(
        Path(out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    ):
        pytest.skip("the refs here live on a case-sensitive volume: GITHUB-MAIN is another ref")
    start = exact_ref(repo, "github-main")
    where = tmp_path / "alias"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    git(where, "switch", "-q", "GITHUB-MAIN")  # the same loose ref, another spelling
    assert out(where, "symbolic-ref", "HEAD") == "refs/heads/GITHUB-MAIN"
    if paused:
        assert git(where, "rebase", conflicting_onto(repo), check=False).returncode != 0
    result = run(program, bw, xw)
    after = exact_ref(repo, "github-main")
    if paused:
        git(where, "rebase", "--abort")
    final = exact_ref(repo, "github-main")
    # Independent of Git's own answer: whatever the program reported must still hold afterwards.
    if result.returncode == 0:
        assert final == after, "a reported move was undone by the abort"
    else:
        assert final == start
    code = "branch-in-use" if paused else "branch-checked-out"
    assert refused(result, name(program), code, status=status(program))


@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_case_alias_is_refused_on_reftable_too(
    program_fixtures: tuple[Builder | None, Transfer | None], tmp_path: Path
) -> None:
    """On reftable `GITHUB-MAIN` is a separate ref; comparing folded names refuses it anyway."""
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, "reftable")
    git(repo, "branch", "GITHUB-MAIN", "refs/heads/github-main")
    where = tmp_path / "alias"
    git(repo, "worktree", "add", "-q", str(where), "GITHUB-MAIN")
    result = run(program, bw, xw)
    assert refused(result, name(program), "branch-checked-out", status=status(program))


# --- 2. an incomplete inventory ----------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_an_unreadable_gitdir_record_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None], backend: str, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, backend)
    where = tmp_path / "checked-out"
    git(repo, "worktree", "add", "-q", str(where), "github-main")
    admin = linked_admin(repo, where)
    before = ledger_files(bw.repo) if bw is not None else None
    (admin / "gitdir").chmod(0)
    try:
        listing = git(repo, "worktree", "list", "--porcelain").stdout
        result = run(program, bw, xw)
    finally:
        (admin / "gitdir").chmod(0o644)
    assert str(where) not in listing  # the inventory left it out
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))
    if bw is not None:
        assert ledger_files(bw.repo) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file")
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_an_unreadable_head_record_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None], tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "checked-out"
    git(repo, "worktree", "add", "-q", str(where), "github-main")
    admin = linked_admin(repo, where)
    (admin / "HEAD").chmod(0)
    try:
        listing = git(repo, "worktree", "list", "--porcelain").stdout
        result = run(program, bw, xw)
    finally:
        (admin / "HEAD").chmod(0o644)
    assert "branch refs/heads/github-main" not in listing  # listed without its branch
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_dot_named_admin_record_is_seen(
    program_fixtures: tuple[Builder | None, Transfer | None], backend: str, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, backend)
    where = tmp_path / "held"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    git(where, "switch", "-q", "github-main")
    assert git(where, "rebase", conflicting_onto(repo), check=False).returncode != 0
    admin = linked_admin(repo, where)
    hidden = admin.with_name(".wt")
    admin.rename(hidden)
    (where / ".git").write_text(f"gitdir: {hidden}\n")  # the backlink Git follows
    assert out(where, "rev-parse", "--absolute-git-dir") == str(hidden)
    result = run(program, bw, xw)
    assert refused(result, name(program), "branch-in-use", status=status(program))


@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_dangling_state_link_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None], tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = "builder" if bw is not None else "transfer"
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    (linked_admin(repo, where) / "rebase-merge").symlink_to(tmp_path / f"{S}-nowhere")
    result = run(program, bw, xw)
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))


def test_the_two_programs_share_one_worktree_scan() -> None:
    """The builder's checker and the transfer script carry the same scan, word for word."""
    root = Path(__file__).resolve().parents[1]
    marker = "# --- worktree holds"
    blocks = []
    for path in ("scripts/github_snapshot_checks.py", "scripts/github_snapshot_transfer.py"):
        text = (root / path).read_text(encoding="utf-8")
        start = text.index(f"{marker} (shared)")
        blocks.append(text[start : text.index(f"{marker} end", start)])
    assert blocks[0] == blocks[1]
