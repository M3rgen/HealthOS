"""State files are read as Git reads them, and HEAD is proven (the ninth review).

1. A paused rebase whose head-name ends in CRLF instead of LF: the scan read bytes and kept the
   CR, so the name did not match and the branch moved; `rebase --abort` then restored the old
   commit. Git trims that whitespace when it reads the file. Now head-name, update-refs and
   BISECT_START are read with universal newlines and trimmed as Git does; content that cannot be
   decoded or parsed is worktree-state-unreadable, never "no match".
2. A linked HEAD naming a tree, a missing object, or a symbolic target under refs/tags/ passed as
   "detached" or as a branch. Now a symbolic HEAD must name refs/heads/..., and a detached one an
   existing commit; anything else is worktree-state-unreadable.

The tenth review: the scan trimmed with Python's Unicode-aware `strip()`, but Git trims only
ASCII whitespace, and U+00A0 is valid in a ref name.

3. `github-main` + U+00A0, checked out or paused in a rebase: Git holds that branch and keeps the
   suffix; the scan removed it, so plain github-main was refused as held and the builder's
   `--branch` with the exact suffixed name found it free.
4. A checked-out `topic.` + U+00A0 (valid, fsck clean): the scan checked the truncated `topic.`
   and refused a healthy worktree as unreadable.
5. The transfer split `git worktree list --porcelain` with `str.splitlines()`, which also ends a
   line at U+0085, U+2028 and U+2029: a worktree on `github-main` + U+0085 read as plain
   github-main checked out. Git ends a porcelain line only at LF.

The eleventh review: the scan also trimmed VT, FF and 0x1c-0x1f, which Git neither trims nor
accepts in a name or an ID. An update-refs record whose old ID starts with VT is invalid to Git,
yet the scan read it as a record and found github-main free.

6. A state line holding one of those six controls is worktree-state-unreadable; space, tab, CR
   and LF are still trimmed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from support.exact_refs import exact_ref
from support.refusals import refused
from test_branch_scripts import ROOT
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_refusals import Builder, S, Transfer
from test_snapshot_refusals import bw as bw
from test_snapshot_refusals import xw as xw
from test_snapshot_worktree_inventory import (
    PROGRAMS,
    conflicting_onto,
    linked_admin,
    name,
    prepared,
    run,
    status,
)
from test_snapshot_worktree_inventory import program_fixtures as program_fixtures
from test_snapshot_worktree_state import ENV, git, out


def program_of(fixtures: tuple[Builder | None, Transfer | None]) -> str:
    return "builder" if fixtures[0] is not None else "transfer"


def crlf(path: Path) -> None:
    """Only the line ends change: LF becomes CRLF."""
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))


# --- 1. state files read as Git reads them -------------------------------------------------------


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("rebase", ["merge", "apply"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_crlf_head_name_still_holds_the_branch(
    program_fixtures: tuple[Builder | None, Transfer | None],
    rebase: str,
    backend: str,
    tmp_path: Path,
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    start = exact_ref(repo, "github-main")
    where = tmp_path / "held"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    git(where, "switch", "-q", "github-main")
    options = ["--apply"] if rebase == "apply" else []
    assert git(where, "rebase", *options, conflicting_onto(repo), check=False).returncode != 0
    folder = "rebase-apply" if rebase == "apply" else "rebase-merge"
    crlf(linked_admin(repo, where) / folder / "head-name")
    result = run(program, bw, xw)
    after = exact_ref(repo, "github-main")
    git(where, "rebase", "--abort")
    final = exact_ref(repo, "github-main")
    # Whatever Git itself says: what the program reported must still hold after the abort.
    assert final == (after if result.returncode == 0 else start)
    assert refused(result, name(program), "branch-in-use", status=status(program))


@pytest.mark.parametrize("state", ["update-refs", "bisect"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_crlf_update_refs_and_bisect_start_still_hold_the_branch(
    program_fixtures: tuple[Builder | None, Transfer | None], state: str, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "held"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    admin = linked_admin(repo, where)
    if state == "bisect":
        git(where, "switch", "-q", "github-main")
        git(where, "bisect", "start")
        git(where, "switch", "-q", "--detach", "github-main")
        crlf(admin / "BISECT_START")
    else:
        tip = out(repo, "rev-parse", "refs/heads/github-main")
        top = out(repo, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", f"{S} top")
        git(where, "switch", "-q", "-c", f"{S}-top", top)
        editor = "sed -i.bak -e 1s/^pick/edit/"
        git(where, "-c", f"sequence.editor={editor}", "rebase", "-i", "--update-refs", f"{tip}^")
        crlf(admin / "rebase-merge" / "update-refs")
    result = run(program, bw, xw)
    assert refused(result, name(program), "branch-in-use", status=status(program))


@pytest.mark.parametrize(
    "content",
    [b"refs/heads/\xff\n", b"refs/heads/one\nrefs/heads/two\n"],
    ids=["undecodable", "two-names"],
)
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_head_name_that_cannot_be_read_as_one_name_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None], content: bytes, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    state = linked_admin(repo, where) / "rebase-merge"
    state.mkdir()
    (state / "head-name").write_bytes(content)
    result = run(program, bw, xw)
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))


@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_update_refs_that_are_not_whole_records_are_refused(
    program_fixtures: tuple[Builder | None, Transfer | None], tmp_path: Path
) -> None:
    """update-refs holds records of three lines (ref, before, after); a partial one is refused."""
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    state = linked_admin(repo, where) / "rebase-merge"
    state.mkdir()
    (state / "update-refs").write_text(f"refs/heads/{S}-other\n{'0' * 40}\n")
    result = run(program, bw, xw)
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))


# --- 2. HEAD proven -----------------------------------------------------------------------------


def set_head(repo: Path, where: Path, kind: str, backend: str) -> None:
    """Point the linked worktree's HEAD at a tree, a missing object or a tag."""
    admin = linked_admin(repo, where)
    tree = out(repo, "rev-parse", "refs/heads/github-main^{tree}")
    missing = "1" * len(tree)
    if backend == "files":
        content = {
            "tree": f"{tree}\n",
            "missing": f"{missing}\n",
            "tag-target": "ref: refs/tags/v9.9.9\n",
        }[kind]
        (admin / "HEAD").write_text(content)
        return
    # reftable: HEAD lives in the worktree's own table; only Git can write it.
    if kind == "tag-target":
        git(repo, "tag", "v9.9.9", "refs/heads/github-main")
        command = ["symbolic-ref", "HEAD", "refs/tags/v9.9.9"]
    else:
        command = ["update-ref", "--no-deref", "HEAD", tree if kind == "tree" else missing]
    written = git(repo, f"--git-dir={admin}", *command, check=False)
    if written.returncode != 0:
        pytest.skip(f"Git refuses to write such a HEAD on reftable: {written.stderr.strip()}")


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("kind", ["tree", "missing", "tag-target"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_head_that_is_not_a_branch_or_a_commit_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None],
    kind: str,
    backend: str,
    tmp_path: Path,
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    set_head(repo, where, kind, backend)
    result = run(program, bw, xw)
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))


# --- 3. only what Git trims ---------------------------------------------------------------------

NBSP = " "  # not whitespace to Git: it stays part of a ref name
SUFFIXED = f"github-main{NBSP}"
HOLDS = ("attached", "merge", "apply")


def hold_suffixed(repo: Path, where: Path, how: str) -> str:
    """Check out `github-main` + U+00A0 at `where`, or pause a conflicting rebase of it there;
    return the ID it holds."""
    git(repo, "branch", SUFFIXED, "refs/heads/github-main")
    git(repo, "worktree", "add", "-q", str(where), SUFFIXED)
    if how != "attached":
        options = ["--apply"] if how == "apply" else []
        assert git(where, "rebase", *options, conflicting_onto(repo), check=False).returncode != 0
        folder = "rebase-apply" if how == "apply" else "rebase-merge"
        head_name = linked_admin(repo, where) / folder / "head-name"
        assert head_name.read_bytes() == f"refs/heads/{SUFFIXED}\n".encode()
    # Git's own answer: it reserves the suffixed branch, and not plain github-main.
    held = out(repo, "rev-parse", f"refs/heads/{SUFFIXED}")
    answer = git(repo, "branch", "-f", SUFFIXED, held, check=False)
    assert answer.returncode != 0 and "used by worktree" in answer.stderr, answer.stderr
    plain = out(repo, "rev-parse", "refs/heads/github-main")
    assert git(repo, "branch", "-f", "github-main", plain, check=False).returncode == 0
    return held


def scan(program: str, repo: Path, ref: str) -> str:
    """What the program's own copy of the shared scan answers for `ref`."""
    module = "github_snapshot_checks" if program == "builder" else "github_snapshot_transfer"
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
        f"import {module} as program\n"
        "print(program.worktree_hold(*sys.argv[1:]))\n"
    )
    common = out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, common, ref],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.removesuffix("\n")


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("how", HOLDS)
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_both_scans_report_the_suffixed_branch_and_not_github_main(
    program_fixtures: tuple[Builder | None, Transfer | None],
    how: str,
    backend: str,
    tmp_path: Path,
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    hold_suffixed(repo, tmp_path / "suffixed", how)
    expected = "checked-out" if how == "attached" else "in-use"
    assert scan(program, repo, f"refs/heads/{SUFFIXED}") == expected
    assert scan(program, repo, "refs/heads/github-main") == "None"


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("how", HOLDS)
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_held_github_main_plus_a_unicode_space_leaves_github_main_free(
    program_fixtures: tuple[Builder | None, Transfer | None],
    how: str,
    backend: str,
    tmp_path: Path,
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    where = tmp_path / "suffixed"
    held = hold_suffixed(repo, where, how)
    start = exact_ref(repo, "github-main")
    result = run(program, bw, xw)
    after = exact_ref(repo, "github-main")
    if how != "attached":
        git(where, "rebase", "--abort")
    assert result.returncode == 0, result.stdout + result.stderr
    assert after != start
    assert exact_ref(repo, "github-main") == after  # the abort restored only its own branch
    assert exact_ref(repo, SUFFIXED) == held


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("how", HOLDS)
def test_the_builder_refuses_the_exact_suffixed_branch_when_held(
    bw: Builder, how: str, backend: str, tmp_path: Path
) -> None:
    repo = prepared("builder", bw, None, backend)
    where = tmp_path / "suffixed"
    held = hold_suffixed(repo, where, how)
    bw.watched = SUFFIXED
    result = bw.run("--branch", SUFFIXED)
    after = exact_ref(repo, SUFFIXED)
    if how != "attached":
        git(where, "rebase", "--abort")
    code = "branch-checked-out" if how == "attached" else "branch-in-use"
    assert refused(result, name("builder"), code, status=status("builder"))
    assert after == held
    assert exact_ref(repo, SUFFIXED) == held


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_checked_out_branch_ending_in_a_unicode_space_is_readable(
    program_fixtures: tuple[Builder | None, Transfer | None], backend: str, tmp_path: Path
) -> None:
    """`topic.` + U+00A0 is a valid name (`topic.` alone is not); a healthy worktree on it is
    no reason to refuse."""
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    topic = f"topic.{NBSP}"
    git(repo, "check-ref-format", f"refs/heads/{topic}")
    assert git(repo, "check-ref-format", "refs/heads/topic.", check=False).returncode != 0
    git(repo, "branch", topic, "refs/heads/github-main")
    git(repo, "worktree", "add", "-q", str(tmp_path / "topic"), topic)
    git(repo, "fsck", "--no-progress", "--no-dangling")
    start = exact_ref(repo, "github-main")
    result = run(program, bw, xw)
    assert result.returncode == 0, result.stdout + result.stderr
    assert exact_ref(repo, "github-main") != start


@pytest.mark.parametrize("backend", ["files", "reftable"])
@pytest.mark.parametrize(
    "suffix", ["", "\u0085", "\u2028", "\u2029"], ids=["plain", "nel", "line-sep", "para-sep"]
)
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_only_the_branch_itself_checked_out_is_refused_whatever_ends_its_name(
    program_fixtures: tuple[Builder | None, Transfer | None],
    suffix: str,
    backend: str,
    tmp_path: Path,
) -> None:
    """Plain github-main checked out is refused; github-main + a Unicode line separator is
    another branch, and a worktree on it leaves github-main free."""
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, backend)
    branch = f"github-main{suffix}"
    if suffix:
        git(repo, "branch", branch, "refs/heads/github-main")
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), branch)
    listing = git(repo, "worktree", "list", "--porcelain").stdout
    assert f"branch refs/heads/{branch}\n" in listing  # one line, ended only by LF
    start = exact_ref(repo, "github-main")
    result = run(program, bw, xw)
    if suffix:
        assert result.returncode == 0, result.stdout + result.stderr
        assert exact_ref(repo, "github-main") != start
        # exact_ref splits its rows with str.splitlines() too, so read this one name directly.
        assert out(repo, "rev-parse", "--verify", f"refs/heads/{branch}") == start
    else:
        assert refused(result, name(program), "branch-checked-out", status=status(program))
        assert exact_ref(repo, "github-main") == start


# --- 6. controls Git does not trim -------------------------------------------------------------

CONTROLS = {"vt": "\x0b", "ff": "\x0c", "fs": "\x1c", "gs": "\x1d", "rs": "\x1e", "us": "\x1f"}
STATE_KINDS = ("update-refs", "head-name", "bisect-start")


def write_state(admin: Path, kind: str, ref: str, before: str = "", after: str = "") -> None:
    """A state file of `kind` in a linked admin record naming `ref`, with `before` and `after`
    around the field Git reads (the old ID of an update-refs record, else the name)."""
    if kind == "bisect-start":
        name = ref.removeprefix("refs/heads/")
        (admin / "BISECT_START").write_text(f"{before}{name}{after}\n", encoding="utf-8")
        return
    state = admin / "rebase-merge"
    state.mkdir()
    if kind == "head-name":
        (state / "head-name").write_text(f"{before}{ref}{after}\n", encoding="utf-8")
    else:
        oid = "0" * 40
        record = f"{ref}\n{before}{oid}{after}\n{oid}\n"
        (state / "update-refs").write_text(record, encoding="utf-8")


@pytest.mark.parametrize("kind", STATE_KINDS)
@pytest.mark.parametrize("control", sorted(CONTROLS))
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_a_state_line_holding_a_control_git_does_not_trim_is_refused(
    program_fixtures: tuple[Builder | None, Transfer | None],
    control: str,
    kind: str,
    tmp_path: Path,
) -> None:
    """Trimmed, `{S}-other` + the control would read as a valid other branch (github-main free);
    Git does not trim it, so the state is malformed and proves nothing."""
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    character = CONTROLS[control]
    # The reviewer's case is the old ID with a leading VT; the others trail or lead the field.
    before, after = (character, "") if kind == "update-refs" or control == "us" else ("", character)
    write_state(linked_admin(repo, where), kind, f"refs/heads/{S}-other", before, after)
    start = exact_ref(repo, "github-main")
    result = run(program, bw, xw)
    assert refused(result, name(program), "worktree-state-unreadable", status=status(program))
    assert exact_ref(repo, "github-main") == start


@pytest.mark.parametrize("kind", STATE_KINDS)
@pytest.mark.parametrize("program_fixtures", PROGRAMS, indirect=True)
def test_space_and_tab_around_a_state_field_are_still_trimmed(
    program_fixtures: tuple[Builder | None, Transfer | None], kind: str, tmp_path: Path
) -> None:
    bw, xw = program_fixtures
    program = program_of(program_fixtures)
    repo = prepared(program, bw, xw, "files")
    where = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(where), "github-main")
    admin = linked_admin(repo, where)
    if kind == "update-refs":
        write_state(admin, kind, " \trefs/heads/github-main\t ")
    else:
        write_state(admin, kind, "refs/heads/github-main", " \t", "\t \r")
    start = exact_ref(repo, "github-main")
    result = run(program, bw, xw)
    assert refused(result, name(program), "branch-in-use", status=status(program))
    assert exact_ref(repo, "github-main") == start
