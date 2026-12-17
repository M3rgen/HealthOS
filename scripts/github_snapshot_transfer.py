"""Move new snapshot commits and their receipts from the protected builder to the publishing clone.

    python3 -I scripts/github_snapshot_transfer.py stage --published <id> --dir <dir>    # builder
    python3 -I scripts/github_snapshot_transfer.py receive --published <id> --dir <dir>  # publisher
    ... stage --initial --dir <dir> and ... receive --initial --dir <dir>  # first snapshot

`<id>` is the full commit ID GitHub `main` shows, recorded independently by the operator (for
example from the GitHub page or the last successful push). That publication is the operator's
assertion: this tool cannot check what GitHub holds. It only refuses when the local snapshot
branch disagrees with the recorded ID.

`stage` reads the builder's private ledger (it stays owner-only) and writes into `<dir>`, which
must be empty, a bundle of `<id>..github-main` and a copy of each new commit's receipt, all mode
0640 and in the directory's group (docs/DEVELOPMENT.md: the `healthos-transfer` group of the two
accounts). `receive` moves `github-main` only after every step succeeded, in this order: the
local branch equals the recorded ID and is not checked out; every staged file is readable by
this account; `git bundle verify`; one head, `refs/heads/github-main`; `git bundle unbundle`
(objects stored, no ref moved); `github_snapshot_receipt.py import --base <id> --tip <tip>`
(every new commit has a valid receipt, or nothing is stored); and last `git update-ref
--no-deref` from the recorded ID only (creating the branch only where it was proven absent).

`github-main` is only ever read and written as the exact raw ref `refs/heads/github-main`
(`read_branch`): proven absent, present with the ID it holds (whether or not that object is
available), symbolic (always refused, an unborn one included) or unreadable. No name is resolved,
so a tag or another ref named like it never stands in for it. The ID and the symbolic target
come from one exact-name `for-each-ref` row, so they describe one moment. The move is done only
when `update-ref` succeeded and the ref read back (again one row: a direct ref) holds the tip.

Exclusive use: Git offers no lock that other Git commands honour across separate commands, on
either ref backend, and `update-ref --no-deref` checks the old ID, not that the ref is direct (a
symbolic ref made just before the write and resolving to that ID is replaced by a direct one; its
target never moves). So each step needs its clone to itself: no other process may change its
refs, symbolic refs or worktree checkouts until the step ends. A change by another writer is
reported from what is read back, never prevented; the read-back after the move is the final
word.

Output: a refusal is one line from REFUSALS below, `github_snapshot_transfer: refused: <code>:
<text>[; <state>][ [details: <file>]]`, printed by `refuse` alone; no output of Git or of the
receipt tool and no path, ID or argument reaches stdout or stderr (they are captured as bytes;
only the standard output a step needs is decoded, strictly). The receipt tool's lines are shown
only after the branch moved. <state> is a phrase from STATES, and only ever what `refuse` read
back at that moment: `github-main` (from `read_branch`) against the ID it held at the start of
`receive` and the transferred tip, or the transfer directory's contents for `stage`. "Holds the
ID it held at the start" is its value now, not proof that it never moved in between. Before the
start is known no state is claimed; an observer that fails says its state is unknown. An
interruption (SIGINT, SIGTERM, SIGHUP) is the refusal `interrupted` with the observed state; a
signal before the handlers are set up, or SIGKILL, may leave no line. Cleanup that fails after a
refusal never replaces it: it is written to the owner-only diagnostic file
<git-common-dir>/healthos-transfer-diagnostics/ (best effort) with the details.

After any refusal of `receive`, and before running it again or pushing, check the exact ref
(`git show-ref --verify refs/heads/github-main`, and that it is not symbolic) and the receipts
(`github_snapshot_receipt.py verify`); `update-unconfirmed` exits 1 even when the branch holds the
tip, because the move was not confirmed.

Exit 0: done. Exit 1: refused (see the line). Exit 3: the step finished (`stage`: everything was
staged; `receive`: the ref read back holds the tip) but its report could not be printed.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import NoReturn

BRANCH = "refs/heads/github-main"
BUNDLE = "snapshot.bundle"
MODE = 0o640
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SECONDS = 300
GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
RECEIPT_TOOL = Path(__file__).resolve().parent / "github_snapshot_receipt.py"
COMPLETE = "complete: every commit between the base and the tip has a valid receipt"
PROGRAM = "github_snapshot_transfer"
# Every refusal, fixed text only ({n} is a position); tests/test_snapshot_refusals.py drives each.
REFUSALS = {
    "usage": "usage: stage|receive --published <full id>|--initial --dir <transfer directory>",
    "directory-unusable": "the transfer directory must be a directory that others cannot reach",
    "directory-not-empty": "the transfer directory is not empty; empty it first",
    "published-id-invalid": "--published takes the full commit ID GitHub main shows",
    "published-id-unknown": "the recorded published ID is not a commit in this clone",
    "branch-unreadable": "cannot read the snapshot branch exactly, or its commit is unavailable",
    "branch-symbolic": "the snapshot branch is a symbolic ref; it must be a branch of its own",
    "builder-branch-missing": "the builder has no snapshot branch",
    "nothing-new": "the snapshot branch has no commit after the recorded published ID",
    "not-descendant": "the snapshot branch does not descend from the recorded published ID",
    "ledger-receipt-missing": "the ledger has no receipt for new commit {n}",
    "ledger-receipt-unreadable": "the ledger's receipt for new commit {n} could not be read",
    "staged-mode": "a staged file did not get mode 0640 and the directory's group; set the "
    "directory's group and setgid bit as docs/DEVELOPMENT.md describes",
    "initial-branch-exists": "--initial needs a clone without github-main",
    "published-mismatch": "github-main is not at the recorded published ID; check which commit "
    "GitHub main shows before transferring",
    "branch-checked-out": "github-main is checked out in a worktree; switch it away first",
    "branch-in-use": "a rebase or bisect in progress in a worktree holds github-main; finish or "
    "abort it first",
    "worktree-state-unreadable": "the rebase or bisect state of a worktree cannot be read; check "
    "the worktrees before anything else",
    "staged-unreadable": "this account cannot read staged file {n}; check the transfer "
    "directory's group and the files' mode 0640",
    "no-receipts": "the transfer directory holds no receipts",
    "bundle-invalid": "the bundle does not verify against this clone",
    "bundle-heads": "the bundle must hold exactly one head, refs/heads/github-main",
    "unbundle-failed": "unbundling did not store the bundle's head",
    "import-refused": "the receipt import refused the staged receipts (details in its own "
    "diagnostic file)",
    "import-incomplete": "the receipt import did not confirm a complete transfer",
    "update-unconfirmed": "the move of github-main was not confirmed (a refusal even when it "
    "holds the tip): check the exact ref and the receipts before running receive again or "
    "pushing",
    "git-failed": "a Git command failed, did not finish within its deadline or answered "
    "unreadable output",
    "interrupted": "the transfer was interrupted",
    "unexpected-failure": "the transfer stopped at an unexpected failure",
}
# What a refusal may say about state: only what `refuse` reads back at that moment (OBSERVE).
STATES = {
    "branch-at-start": "github-main holds the ID it held when this transfer started (its value "
    "now, not proof that it never moved)",
    "branch-at-tip": "github-main holds the ID of the transferred tip",
    "branch-elsewhere": "github-main holds another ID, one this transfer did not write",
    "branch-absent": "github-main does not exist",
    "branch-symbolic": "github-main is a symbolic ref",
    "branch-unknown": "github-main could not be read, its state is unknown: check it before "
    "anything else",
    "directory-empty": "nothing staged",
    "directory-not-empty": "the transfer directory still holds files: empty it before staging "
    "again",
    "directory-unknown": "the transfer directory could not be read",
}
DIAGNOSTICS = "healthos-transfer-diagnostics"
# Set once the start state is known: what reads the state back (a STATES key), and the key to
# report when that reading itself fails unexpectedly.
OBSERVE: tuple[Callable[[], str], str] | None = None
# Cleanup failures after a refusal: written to the diagnostic file, never in place of the reason.
CLEANUP: list[str] = []


class Interrupted(BaseException):
    """SIGTERM or SIGHUP, raised where the script is, like KeyboardInterrupt for SIGINT."""


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise Interrupted(number)


def quiet_signals() -> None:
    """While a refusal is decided and printed, further signals are ignored."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


class Refused(Exception):
    """A step failed: `code` names it (REFUSALS); `detail` may name paths or IDs, never shown."""

    def __init__(self, code: str, detail: str = "", number: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.number = number


def witness(lines: Sequence[str]) -> str:
    """Write `lines` to a new owner-only file (best effort); " [details: ...]" or "" if not."""
    if not lines:
        return ""
    try:
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        directory = Path(common, DIAGNOSTICS)
        name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}.log"
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return ""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(directory / name, flags, 0o600), "w", encoding="utf-8") as stream:
            stream.write("".join(f"{line}\n" for line in lines))
    except (Refused, OSError, ValueError):
        return ""
    return f" [details: {DIAGNOSTICS}/{name}]"


def observed_state() -> str:
    """The STATES phrase for what is read back now, or "" before the start state is known."""
    if OBSERVE is None:
        return ""
    observe, unknown = OBSERVE
    try:
        return "; " + STATES[observe()]
    except Exception:  # an observer that cannot read says so; it never guesses
        return "; " + STATES[unknown]


def refuse(code: str, number: int | None = None, detail: str = "") -> NoReturn:
    """The only place this script prints a refusal."""
    quiet_signals()
    text = REFUSALS.get(code)
    if text is None:
        code, text = "unexpected-failure", REFUSALS["unexpected-failure"]
    state = observed_state()
    where = witness([line for line in (f"{code}: {detail}" if detail else "", *CLEANUP) if line])
    line = f"{PROGRAM}: refused: {code}: {text.replace('{n}', str(number or 0))}{state}{where}"
    print(line, file=sys.stderr)
    raise SystemExit(1)


def run(*command: str, code: str = "git-failed") -> bytes:
    """Stdout bytes of a command that must succeed; nothing it writes reaches the terminal."""
    environment = {**os.environ, **GIT_ENV}
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=SECONDS,
            env=environment,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise Refused(code, f"{command[:2]}: {exc.__class__.__name__}") from exc
    if result.returncode != 0:
        # Diagnostic only, so decoded tolerantly; it never reaches the terminal.
        error = result.stderr[-2000:].decode("utf-8", "replace")
        raise Refused(code, f"{command[:2]} exited {result.returncode}: {error}")
    return result.stdout


def text(data: bytes, code: str) -> str:
    """Standard output whose content matters: strict UTF-8, or the step is refused."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused(code, "output is not UTF-8") from exc


def git(*args: str, code: str = "git-failed") -> str:
    return text(run("git", *args, code=code), code)


def full_id(value: str) -> str:
    if not OID.fullmatch(value):
        raise Refused("published-id-invalid")
    if git("cat-file", "-t", value, code="published-id-unknown").strip() != "commit":
        raise Refused("published-id-unknown")
    return value


def probe(*args: str) -> tuple[int, bytes]:
    """Exit status and stdout of a Git read whose status carries the answer; never raises for a
    failed or stalled command (status -1)."""
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            check=False,
            timeout=SECONDS,
            env={**os.environ, **GIT_ENV},
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError):
        return -1, b""
    return result.returncode, result.stdout


@dataclass(frozen=True)
class RefRead:
    """One read of the exact raw ref: absent, present (with the ID it holds), symbolic or
    unreadable. Whether that object is available is a separate question (`is_commit`)."""

    state: str
    oid: str | None = None


def read_branch(ref: str = BRANCH) -> RefRead:
    """The only way this script reads a branch: the exact raw ref, no name resolved, no symbolic
    ref followed, no object needed."""
    exists, _ = probe("show-ref", "--exists", ref)
    if exists == 2:
        return RefRead("absent")
    if exists != 0:
        return RefRead("unreadable")
    # The ID and the symbolic target in one exact-name row: they describe one moment.
    status, listed = probe("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref)
    if status != 0:
        return RefRead("unreadable")
    rows = [line.split(b"\0") for line in listed.splitlines()]
    rows = [row for row in rows if row[0] == ref.encode()]
    if not rows:
        # A symbolic ref whose target does not exist lists no row.
        symbolic, _ = probe("symbolic-ref", "-q", ref)
        return RefRead("symbolic" if symbolic == 0 else "unreadable")
    if len(rows) != 1 or len(rows[0]) != 3:
        return RefRead("unreadable")
    _, oid, target = rows[0]
    if target:
        return RefRead("symbolic")
    if OID.fullmatch(oid.decode("ascii", "replace")):
        return RefRead("present", oid.decode("ascii"))
    return RefRead("unreadable")


# --- worktree holds (shared): word for word in github_snapshot_checks.py and
# github_snapshot_transfer.py (tests/test_snapshot_worktree_inventory.py compares them).
# Git reserves a branch for every worktree that has it checked out or has an operation in
# progress on it: a rebase whose head-name (merge or apply backend) or pending update-refs name
# it, or a bisect started from it. `git worktree list --porcelain` is no proof: it exits 0 while
# leaving out a worktree whose admin record cannot be read, and says `detached` during a rebase.
# So every admin record (the common directory, and every entry under its worktrees/, dot names
# included) must prove its state: a HEAD that Git reads for that record (`git --git-dir=<record>`,
# which also covers reftable) as a valid refs/heads/ name or as the ID of an existing commit, a
# readable `gitdir` record for each linked one, and in-progress state made of real directories
# and regular files only. State files are read as Git reads them: universal line ends, each line
# trimmed of space, tab, CR and LF only (U+00A0 and other Unicode spaces are valid in a ref name,
# and Git keeps them), and a line holding VT, FF or 0x1c-0x1f is malformed; content that cannot be
# decoded or parsed proves nothing. Git's own output loses only its final newline. Branch names
# are compared case-insensitively and by Unicode normalisation form: on a case-insensitive volume
# the files backend stores two such spellings as one loose ref, and comparing them alike
# everywhere (reftable included, where they are distinct refs) only makes refusal stricter.
WORKTREE_GIT_ENV_DROPPED = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)
# What a state-file line is trimmed of: what Git trims (space, tab, CR, LF). Nothing outside
# ASCII is trimmed: U+00A0 belongs to the name.
WORKTREE_BLANKS = " \t\r\n"
# The other ASCII characters `str.strip()` would remove. Git neither trims them nor accepts them
# in a name or an ID, so a state file holding one is refused, never trimmed into a valid record.
WORKTREE_CONTROLS = "\x0b\x0c\x1c\x1d\x1e\x1f"


class WorktreeStateUnreadable(Exception):
    """A worktree record whose state cannot be proven (missing, unreadable, linked, ambiguous)."""


def fold_ref(name: str) -> str:
    """One spelling for ref names a case- or normalisation-insensitive volume stores as one."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def worktree_git(record: str, *args: str) -> tuple[int, str]:
    """Git run on one admin record; status -1 when it could not run or finish."""
    environment = {
        key: value for key, value in os.environ.items() if key not in WORKTREE_GIT_ENV_DROPPED
    }
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(
            ["git", f"--git-dir={record}", *args],
            capture_output=True,
            check=False,
            timeout=60,
            env=environment,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return result.returncode, result.stdout.decode("utf-8", "surrogateescape")


def worktree_output(text: str) -> str:
    """One line of Git's output without its final newline; nothing else is removed."""
    return text[:-1] if text.endswith("\n") else text


def worktree_entry(path: str, directory: bool) -> bool:
    """False only when `path` does not exist; True for a real directory (searchable) or a
    regular file. A link, another type or a lookup error proves nothing and refuses."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise WorktreeStateUnreadable(f"{path}: {exc}") from exc
    if directory:
        if not stat.S_ISDIR(info.st_mode) or not os.access(path, os.R_OK | os.X_OK):
            raise WorktreeStateUnreadable(f"{path}: not a searchable real directory")
    elif not stat.S_ISREG(info.st_mode):
        raise WorktreeStateUnreadable(f"{path}: not a regular file")
    return True


def worktree_bytes(path: str) -> bytes | None:
    """A state file's content; None when it does not exist."""
    if not worktree_entry(path, directory=False):
        return None
    try:
        with open(path, "rb") as stream:
            return stream.read()
    except OSError as exc:
        raise WorktreeStateUnreadable(f"{path}: {exc}") from exc


def worktree_lines(path: str) -> list[str] | None:
    """A state file's non-empty lines as Git reads them: UTF-8, CRLF, CR or LF line ends, each
    line trimmed of WORKTREE_BLANKS, none holding WORKTREE_CONTROLS; None when it does not exist."""
    data = worktree_bytes(path)
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorktreeStateUnreadable(f"{path}: not UTF-8") from exc
    if any(control in text for control in WORKTREE_CONTROLS):
        raise WorktreeStateUnreadable(f"{path}: a control character Git does not trim")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    trimmed = [line.strip(WORKTREE_BLANKS) for line in lines]
    return [line for line in trimmed if line]


def worktree_name(path: str) -> str | None:
    """The one name a state file holds (head-name, BISECT_START); None when it does not exist."""
    lines = worktree_lines(path)
    if lines is None:
        return None
    if len(lines) != 1:
        raise WorktreeStateUnreadable(f"{path}: not exactly one name")
    return lines[0]


def worktree_pending_refs(path: str) -> list[str]:
    """The refs a rebase's update-refs file names: records of a ref, its old and its new ID."""
    lines = worktree_lines(path)
    if lines is None:
        return []
    oid = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
    if len(lines) % 3 or not all(oid.fullmatch(line) for line in lines[1::3] + lines[2::3]):
        raise WorktreeStateUnreadable(f"{path}: not whole records of a ref and two IDs")
    return lines[0::3]


def worktree_head(record: str) -> str | None:
    """The branch a record's HEAD names, or None for the ID of an existing commit."""
    status, name = worktree_git(record, "symbolic-ref", "-q", "HEAD")
    if status == 0:
        name = worktree_output(name)
        valid, _ = worktree_git(record, "check-ref-format", name)
        if name.startswith("refs/heads/") and valid == 0:
            return name
    elif status == 1:
        status, oid = worktree_git(record, "rev-parse", "-q", "--verify", "HEAD")
        oid = worktree_output(oid)
        if status == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            status, kind = worktree_git(record, "cat-file", "-t", oid)
            if status == 0 and worktree_output(kind) == "commit":
                return None
    raise WorktreeStateUnreadable(f"{record}: HEAD is neither a branch nor an existing commit")


def worktree_hold(common: str, ref: str) -> str | None:
    """ "checked-out" or "in-use" when any worktree record holds `ref`, None when none does."""
    target = fold_ref(ref)
    short = fold_ref(ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref)
    status, bare = worktree_git(common, "rev-parse", "--is-bare-repository")
    bare = worktree_output(bare)
    if status != 0 or bare not in ("true", "false"):
        raise WorktreeStateUnreadable(f"{common}: cannot tell whether it is bare")
    if not worktree_entry(common, directory=True):
        raise WorktreeStateUnreadable(f"{common}: missing")
    records = [(common, bare == "true")]
    linked = os.path.join(common, "worktrees")
    if worktree_entry(linked, directory=True):
        try:
            names = sorted(os.listdir(linked))
        except OSError as exc:
            raise WorktreeStateUnreadable(f"{linked}: {exc}") from exc
        for entry in names:
            record = os.path.join(linked, entry)
            if not worktree_entry(record, directory=True):
                raise WorktreeStateUnreadable(f"{record}: vanished")
            if worktree_bytes(os.path.join(record, "gitdir")) is None:
                raise WorktreeStateUnreadable(f"{record}: no gitdir record")
            records.append((record, False))
    for record, bare_main in records:
        if not bare_main:
            head = worktree_head(record)
            if head is not None and fold_ref(head) == target:
                return "checked-out"
        for folder in ("rebase-merge", "rebase-apply"):
            if worktree_entry(os.path.join(record, folder), directory=True):
                name = worktree_name(os.path.join(record, folder, "head-name"))
                if name is not None and fold_ref(name) == target:
                    return "in-use"
        pending = worktree_pending_refs(os.path.join(record, "rebase-merge", "update-refs"))
        if target in (fold_ref(line) for line in pending):
            return "in-use"
        start = worktree_name(os.path.join(record, "BISECT_START"))
        if start is not None and fold_ref(start) in (target, short):
            return "in-use"
    return None


# --- worktree holds end


def refuse_if_held() -> None:
    """Refuse when any worktree record holds github-main or cannot prove its state."""
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    try:
        held = worktree_hold(common, BRANCH)
    except WorktreeStateUnreadable as exc:
        raise Refused("worktree-state-unreadable", str(exc)) from exc
    if held == "checked-out":
        raise Refused("branch-checked-out")
    if held is not None:
        raise Refused("branch-in-use")


def is_commit(oid: str) -> bool:
    status, kind = probe("cat-file", "-t", oid)
    return status == 0 and kind == b"commit\n"


def write_branch(new: str, old: str | None) -> None:
    """The only way this script writes a branch: the exact ref, without following a symbolic
    ref, from the expected old ID (or created only where it was proven absent)."""
    run("git", "update-ref", "--no-deref", BRANCH, new, old if old is not None else "0" * len(new))


def watch_branch(start: RefRead, tip: list[str]) -> None:
    """From here on a refusal reports github-main as read back against `start` (and the tip)."""

    def observe() -> str:
        now = read_branch()
        if now.state != "present":
            return {"absent": "branch-absent", "symbolic": "branch-symbolic"}.get(
                now.state, "branch-unknown"
            )
        if start.state == "present" and now.oid == start.oid:
            return "branch-at-start"
        if tip and now.oid == tip[0]:
            return "branch-at-tip"
        return "branch-elsewhere"

    global OBSERVE
    OBSERVE = (observe, "branch-unknown")


def watch_directory(directory: str) -> None:
    """From here on a refusal of `stage` reports whether the transfer directory holds files."""

    def observe() -> str:
        try:
            return "directory-not-empty" if any(Path(directory).iterdir()) else "directory-empty"
        except OSError:
            return "directory-unknown"

    global OBSERVE
    OBSERVE = (observe, "directory-unknown")


def transfer_directory(path: str) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise Refused("directory-unusable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o007:
        raise Refused("directory-unusable")
    return info


def stage(published: str | None, directory: str) -> list[str]:
    folder = transfer_directory(directory)
    if any(Path(directory).iterdir()):
        raise Refused("directory-not-empty")
    watch_directory(directory)
    try:
        return write_stage(published, directory, folder)
    except BaseException:
        # Nothing half-staged stays behind for the publishing account to pick up. A cleanup
        # failure is noted for the diagnostic file; the reason in flight stays the reason.
        try:
            for path in list(Path(directory).iterdir()):
                try:
                    path.unlink()
                except OSError as exc:
                    CLEANUP.append(f"cleanup: a staged file was not removed: {exc}")
        except OSError as exc:
            CLEANUP.append(f"cleanup: the transfer directory could not be listed: {exc}")
        raise


def write_stage(published: str | None, directory: str, folder: os.stat_result) -> list[str]:
    head = read_branch()
    if head.state == "absent":
        raise Refused("builder-branch-missing")
    if head.state == "symbolic":
        raise Refused("branch-symbolic")
    if head.state != "present" or head.oid is None or not is_commit(head.oid):
        raise Refused("branch-unreadable", f"snapshot branch read: {head.state}")
    tip = head.oid
    if published is not None:
        published = full_id(published)
        count = git("rev-list", "--count", f"{published}..{tip}").strip()
        if not re.fullmatch(r"[0-9]+", count):
            raise Refused("git-failed", "rev-list --count answered no number")
        if count == "0":
            raise Refused("nothing-new")
        # Status 1 is the answer "no"; any other failure is not an answer.
        status, _ = probe("merge-base", "--is-ancestor", published, tip)
        if status == 1:
            raise Refused("not-descendant")
        if status != 0:
            raise Refused("git-failed", f"merge-base --is-ancestor exited {status}")
    commits = git("rev-list", tip if published is None else f"{published}..{tip}").split()
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    store = common / "healthos-snapshot-audit" / "v1" / ("sha1" if len(tip) == 40 else "sha256")
    bundle = Path(directory, BUNDLE)
    git("bundle", "create", str(bundle), BRANCH if published is None else f"{published}..{BRANCH}")
    # The bundle names the branch; it must hold exactly the tip read above.
    if git("bundle", "list-heads", str(bundle)).splitlines() != [f"{tip} {BRANCH}"]:
        raise Refused("bundle-heads", "the snapshot branch moved while staging")
    os.chmod(bundle, MODE)
    staged = [bundle]
    for index, oid in enumerate(commits, start=1):
        try:
            data = (store / f"{oid}.json").read_bytes()
        except FileNotFoundError as exc:
            raise Refused("ledger-receipt-missing", str(oid), index) from exc
        except OSError as exc:  # it may exist: this is not proof that it is missing
            raise Refused("ledger-receipt-unreadable", f"{oid}: {exc}", index) from exc
        target = Path(directory, f"receipt-{index:04d}.json")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(target, flags, MODE)
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), MODE)
            stream.write(data)
        staged.append(target)
    for path in staged:
        info = os.lstat(path)
        if stat.S_IMODE(info.st_mode) != MODE or info.st_gid != folder.st_gid:
            raise Refused("staged-mode")
    return [f"staged: the bundle and {len(commits)} receipt(s), mode 0640, the directory's group"]


def receive(published: str | None, directory: str) -> list[str]:
    transfer_directory(directory)
    start = read_branch()
    tip_seen: list[str] = []
    watch_branch(start, tip_seen)
    if start.state == "symbolic":
        raise Refused("branch-symbolic")
    if start.state == "unreadable":
        raise Refused("branch-unreadable")
    base = start.oid
    if published is None:
        if start.state != "absent":
            raise Refused("initial-branch-exists")
    elif base != full_id(published):
        raise Refused("published-mismatch")
    worktrees = git("worktree", "list", "--porcelain")
    # Git ends a porcelain line only at LF; str.splitlines() would also end one inside a branch
    # name at U+0085, U+2028 or U+2029 and read `github-main` + U+0085 as github-main.
    if f"branch {BRANCH}" in worktrees.split("\n"):
        raise Refused("branch-checked-out")
    refuse_if_held()
    bundle = Path(directory, BUNDLE)
    records = sorted(Path(directory).glob("receipt-*.json"))
    for index, path in enumerate([bundle, *records], start=1):
        try:
            with open(path, "rb") as stream:
                stream.read(1)
        except OSError as exc:
            raise Refused("staged-unreadable", "", index) from exc
    if not records:
        raise Refused("no-receipts")
    git("bundle", "verify", str(bundle), code="bundle-invalid")
    heads = git("bundle", "list-heads", str(bundle), code="bundle-invalid").splitlines()
    if len(heads) != 1 or not re.fullmatch(rf"({OID.pattern}) {BRANCH}", heads[0]):
        raise Refused("bundle-heads")
    tip = heads[0].split()[0]
    tip_seen.append(tip)
    unbundled = git("bundle", "unbundle", str(bundle), code="unbundle-failed")
    if heads[0] not in unbundled.splitlines():
        raise Refused("unbundle-failed")
    if git("cat-file", "-t", tip, code="unbundle-failed").strip() != "commit":
        raise Refused("unbundle-failed")
    importing = [sys.executable, "-I", str(RECEIPT_TOOL), "import", "--tip", tip]
    if base is not None:
        importing += ["--base", base]
    imported = text(
        run(*importing, *(str(path) for path in records), code="import-refused"),
        "import-incomplete",
    )
    # An exit status alone never approves: the import must say the transfer is complete. Its
    # lines are shown only after the branch moved.
    if COMPLETE not in imported.splitlines():
        raise Refused("import-incomplete")
    move_branch(tip, base)
    return [*imported.splitlines(), f"github-main moved to {tip}; next: make ci-gate REV={tip}"]


def move_branch(tip: str, base: str | None) -> None:
    """The only change to the branch, from the recorded published ID (or from absent) only.

    Done only when `update-ref` succeeded and the branch read back is the tip; any other result
    is `update-unconfirmed`, whose line then says what the branch was read back at.
    """
    confirmed = False
    try:
        write_branch(tip, base)
        confirmed = True
    except Refused as exc:
        detail = exc.detail
    else:
        detail = "update-ref succeeded"
    now = read_branch()
    if not (confirmed and now.state == "present" and now.oid == tip):
        raise Refused("update-unconfirmed", f"{detail}; read back: {now.state}")


class Parser(argparse.ArgumentParser):
    """A usage error is a refusal too: argparse would print the offending argument."""

    def error(self, message: str) -> NoReturn:
        raise Refused("usage", message)


def main(argv: Sequence[str] | None = None) -> int:
    parser = Parser(prog="github_snapshot_transfer.py")
    parser.add_argument("step", choices=("stage", "receive"))
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--published", help="full ID GitHub main shows, recorded by the operator")
    which.add_argument("--initial", action="store_true", help="first snapshot, empty receiver")
    parser.add_argument("--dir", required=True, help="the transfer directory")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        arguments = parser.parse_args(argv)
        step = stage if arguments.step == "stage" else receive
        report = step(arguments.published, arguments.dir)
    except Refused as exc:
        refuse(exc.code, exc.number, exc.detail)
    except (KeyboardInterrupt, Interrupted):
        refuse("interrupted")
    except Exception as exc:  # default refusal; its line still says what was read back
        refuse("unexpected-failure", detail=exc.__class__.__name__)
    # Done (the move was read back). Reporting is separate: a failure here, or a signal, is
    # exit 3, never a refusal and never "unchanged".
    try:
        print("\n".join(report))
        sys.stdout.flush()
    except BaseException:
        quiet_signals()
        # Nothing more can be shown; keep the interpreter's last flush from failing too.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
