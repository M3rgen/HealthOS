"""Every refusal of the four publication programs, driven, with private-looking data everywhere.

The builder (scripts/github_snapshot.sh with its checker), the pre-push hook, the receipt tool and
the transfer script each print a refusal only through one function, as one line from a fixed
table. This file

1. reads each table and the program's source: every refusal the source raises names a table
   entry, every entry is raised somewhere, and only the one function writes to the terminal;
2. drives every table entry in a run where an invented sentinel sits in every input a refusal
   could otherwise repeat: arguments, tree paths, file contents, commit messages, ref names,
   receipt fields, scanner output and Git's own error text (a `git` that prints the sentinel on
   stderr for every call). The run must end with exactly the expected line(s), in the exact
   shape, the table's status, and no sentinel on stdout or stderr.

A table entry without a driver below fails, so a new refusal needs a driven test.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.exact_refs import exact_ref
from support.foreign_owner import owned_by_another_user
from support.refusals import (
    builder_table,
    hook_table,
    printed_states,
    receipt_table,
    refused,
    transfer_table,
)
from support.snapshot_receipts import (
    configure,
    enroll,
    envelope_for,
    install_stand_in,
    payload_for,
    record_snapshot,
    store_path,
    write_record,
)
from test_branch_scripts import MIGRATION, ROOT, Repo
from test_github_location_publication import LAT, LON
from test_github_publication import PRIVATE_URL, ZERO, git_shim, push, record_gate
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo

from scripts import github_snapshot_receipt as receipts

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("ssh-keygen") is None,
    reason="git and ssh-keygen are required",
)

S = "zq7sentinel"
REAL_GIT = shutil.which("git") or "git"
# Every git call prints the sentinel on stderr; $HOME/git-fault lines "<glob>\t<status>" fail the
# calls whose " <arguments> " match, again with the sentinel on stderr.
GIT_SENTINEL = f'''echo "{S} git says" >&2
if [ -f "$HOME/git-fault" ]; then
  while IFS="$(printf '\\t')" read -r pattern status; do
    case " $* " in $pattern) echo "{S} git fault" >&2; exit "$status" ;; esac
  done < "$HOME/git-fault"
fi'''


def no_sentinel(result: subprocess.CompletedProcess[str]) -> None:
    assert S not in result.stdout, result.stdout
    assert S not in result.stderr, result.stderr


def fault(home: Path, pattern: str, status: int) -> None:
    with open(home / "git-fault", "a", encoding="utf-8") as stream:
        stream.write(f"{pattern}\t{status}\n")


def sentinel_git(home: Path) -> None:
    git = home / "bin/git"
    git.write_text(f'#!/bin/sh\n{GIT_SENTINEL}\nexec "{REAL_GIT}" "$@"\n')
    git.chmod(0o755)


def sentinel_scanner(home: Path) -> None:
    """Gitleaks that prints the sentinel; $HOME/scanner-mode: pass, reject, sleep, kill-parent."""
    scanner = home / "bin/gitleaks"
    scanner.write_text(
        '#!/bin/sh\nif [ "$*" = version ]; then echo 8.30.1; exit 0; fi\n'
        f'echo "{S} scanner out"; echo "{S} scanner err" >&2\n'
        'if [ "$1" = stdin ]; then cat >/dev/null; fi\n'
        'mode=$(cat "$HOME/scanner-mode" 2>/dev/null || echo pass)\n'
        'case "$mode" in\n'
        "  reject) exit 1 ;;\n"
        '  reject-stdin) [ "$1" = stdin ] && exit 1 ;;\n'
        '  sleep) touch "$HOME/scanner-started"; exec sleep 30 ;;\n'
        "  kill-parent) kill -9 $PPID; exit 1 ;;\n"
        "esac\nexit 0\n"
    )
    scanner.chmod(0o755)


def restricted_path(home: Path, without: str) -> str:
    """A PATH with the tools the programs need, minus `without`."""
    folder = home / f"path-without-{without}"
    folder.mkdir()
    for name in (
        "bash sh env mktemp dirname rm rmdir mkdir chmod sed head grep tr awk cat date ls "
        "python3 sleep touch kill"
    ).split():
        found = shutil.which(name)
        if found and name != without:
            (folder / name).symlink_to(found)
    for name in ("git", "gitleaks"):
        if name != without:
            (folder / name).symlink_to(home / "bin" / name)
    return str(folder)


# --- 1. the tables and the sources -------------------------------------------------------------


def source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def shell_functions(text: str) -> dict[str, str]:
    """Each top-level function of a Bash script, `name() {` to its closing `}`: name -> body."""
    return dict(re.findall(r"^([a-z_]+)\(\) \{\n(.*?)^\}$", text, re.M | re.S)) | {
        name: body for name, body in re.findall(r"^([a-z_]+)\(\) \{ (.*) \}$", text, re.M)
    }


def shell_refusal_functions(text: str) -> set[str]:
    """The functions that print a refusal line, and those that hand them their code ($1/$@)."""
    functions = shell_functions(text)
    found = {name for name, body in functions.items() if ": refused: " in body}
    while True:
        callers = {
            name
            for name, body in functions.items()
            if re.search(rf'\b(?:{"|".join(found)}) "\$(?:1|@)"', body)
        }
        if callers <= found:
            return found
        found |= callers


def shell_codes(text: str) -> set[str]:
    """Every literal code passed to a refusal function anywhere in the script."""
    names = "|".join(sorted(shell_refusal_functions(text)))
    return set(re.findall(rf"(?:^|[\s;|&({{]|\|\|)(?:{names}) ([a-z][a-z0-9-]*)\b", text, re.M))


def refusal_callables(tree: ast.Module) -> set[str]:
    """Classes whose `__init__` takes `code` first (and their subclasses), and functions whose
    first parameter is `code`: the program's own ways to raise or print a refusal."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and [a.arg for a in node.args.args[:1]] == ["code"]:
            found.add(node.name)
        if isinstance(node, ast.ClassDef) and any(
            isinstance(item, ast.FunctionDef)
            and item.name == "__init__"
            and [arg.arg for arg in item.args.args[1:2]] == ["code"]
            for item in node.body
        ):
            found.add(node.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and any(
            isinstance(base, ast.Name) and base.id in found for base in node.bases
        ):
            found.add(node.name)
    return found


def code_defaults(node: ast.FunctionDef) -> list[ast.expr | None]:
    """The defaults of the parameters named `code`, positional or keyword-only."""
    positional = node.args.args[len(node.args.args) - len(node.args.defaults) :]
    pairs = [
        *zip(positional, node.args.defaults, strict=True),
        *zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True),
    ]
    return [default for arg, default in pairs if arg.arg == "code"]


def python_codes(text: str) -> set[str]:
    """Every literal code a Python program raises or prints a refusal with: the first argument
    of a refusal callable (derived above), any `code=` keyword and any default of a parameter
    named `code`."""
    tree = ast.parse(text)
    callables = refusal_callables(tree)
    values: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if getattr(node.func, "id", getattr(node.func, "attr", "")) in callables:
                values += node.args[:1]
            values += [keyword.value for keyword in node.keywords if keyword.arg == "code"]
        if isinstance(node, ast.FunctionDef):
            values += code_defaults(node)
    return {
        value.value
        for value in values
        if isinstance(value, ast.Constant) and isinstance(value.value, str)
    }


def raised_codes() -> dict[str, set[str]]:
    builder = source("scripts/github_snapshot.sh")
    checker = python_codes(source("scripts/github_snapshot_checks.py"))
    # The builder passes on only the checker codes its case list names; any other is
    # checker-failed. Every code the checker writes must be one it passes on.
    passed = re.search(r'case "\$code" in\n(.*?)\)\n\s*refuse "\$code"', builder, re.S)
    assert passed, "the builder's list of checker codes"
    forwarded = set(re.findall(r"[a-z][a-z0-9-]+", passed[1]))
    assert checker - {"checker-failed"} <= forwarded, checker - forwarded
    return {
        "github_snapshot": shell_codes(builder) | checker,
        "pre-push": shell_codes(source("scripts/hooks/pre-push")),
        "github_snapshot_receipt": python_codes(source("scripts/github_snapshot_receipt.py")),
        "github_snapshot_transfer": python_codes(source("scripts/github_snapshot_transfer.py")),
    }


TABLES = {
    "github_snapshot": lambda: {code: text for code, (_, text) in builder_table().items()},
    "pre-push": hook_table,
    "github_snapshot_receipt": receipt_table,
    "github_snapshot_transfer": transfer_table,
}


@pytest.mark.parametrize("program", sorted(TABLES))
def test_every_raised_refusal_is_listed_and_every_entry_is_raised(program: str) -> None:
    table = set(TABLES[program]())
    raised = raised_codes()[program]
    assert raised - table == set(), f"{program} raises codes missing from its table"
    assert table - raised == set(), f"{program} lists codes it never raises"


# A write to a terminal descriptor: after the capture, the builder's are 8 and 9 and the hook's
# checked run has only 9; /dev/tty and /dev/std* count too.
TERMINAL = re.compile(r"[0-9]*>>?\s*&\s*[89]\b|/dev/(?:tty|stdout|stderr|fd/[0-9])")


def enclosing_shell_function(text: str, index: int) -> str:
    """The top-level function a character of a Bash script lies in, or "" at top level."""
    best = ""
    for match in re.finditer(r"^([a-z_]+)\(\) \{(?: [^\n]* \}$|\n.*?^\}$)", text, re.M | re.S):
        if match.start() <= index < match.end():
            best = match[1]
    return best


def terminal_writers(path: str, setup: tuple[str, ...]) -> set[str]:
    """The functions (or exact top-level lines) of a Bash script that write to the terminal."""
    text = source(path)
    writers = set()
    for match in TERMINAL.finditer(text):
        line_start = text.rindex("\n", 0, match.start()) + 1
        line = text[line_start : text.index("\n", match.start())].strip()
        if line in setup:
            continue
        writers.add(enclosing_shell_function(text, match.start()) or line)
    return writers


def sys_stream(node: ast.AST, names: tuple[str, ...] = ("stderr", "__stderr__")) -> bool:
    """`sys.stderr` (or another `sys` stream named in `names`); a CompletedProcess's own
    .stderr is not a stream."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr in names
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


STREAMS = ("stderr", "__stderr__", "stdout", "__stdout__")


def writes(node: ast.AST, stderr_only: bool) -> bool:
    """A write to the terminal: sys.stderr (and, unless `stderr_only`, sys.stdout or any
    print() call), or os.write to descriptor 1 or 2."""
    if sys_stream(node, ("stderr", "__stderr__") if stderr_only else STREAMS):
        return True
    if not isinstance(node, ast.Call):
        return False
    if not stderr_only and getattr(node.func, "id", "") == "print":
        return True
    return (
        getattr(node.func, "attr", "") == "write"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value in ((2,) if stderr_only else (1, 2))
    )


def python_terminal_writers(path: str, stderr_only: bool = False) -> set[str]:
    """The functions of a Python program that write to the terminal (see `writes`); a write
    outside any function fails."""
    tree = ast.parse(source(path))
    writers = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if writes(node, stderr_only)
    }
    everywhere = sum(1 for node in ast.walk(tree) if writes(node, stderr_only))
    in_functions = sum(
        1
        for top in tree.body
        if isinstance(top, (ast.FunctionDef, ast.ClassDef))
        for node in ast.walk(top)
        if writes(node, stderr_only)
    )
    assert everywhere == in_functions, f"{path} writes to the terminal outside a function"
    return writers


def python_write_sites(path: str) -> list[tuple[str, str]]:
    """Every terminal write of a Python program, as (function, its source text), sorted: one entry
    per call site. A sys stream is recorded with the call it is used in (`sys.stdout.flush()`,
    not just `sys.stdout`), so changing what is done with a stream changes the list; a stream
    passed as print()'s `file` is part of that print() entry."""
    tree = ast.parse(source(path))
    sites = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        parents = {
            child: node for node in ast.walk(function) for child in ast.iter_child_nodes(node)
        }
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and writes(node, False):
                sites.append((function.name, ast.unparse(node)))
            elif sys_stream(node, STREAMS):
                parent = parents.get(node)
                owner = parents.get(parent) if parent is not None else None
                if (
                    isinstance(parent, ast.keyword)
                    and isinstance(owner, ast.Call)
                    and writes(owner, False)
                ):
                    continue  # print(..., file=sys.stderr): recorded with that counted call
                call = parents.get(parent) if isinstance(parent, ast.Attribute) else None
                used = call if isinstance(call, ast.Call) and call.func is parent else node
                sites.append((function.name, ast.unparse(used)))
    return sorted(sites)


# The reviewed write sites: refusals on stderr through the one function; the success reports.
RECEIPT_WRITES = [
    ("emit", "print(f'{PROGRAM}: refused: {code}: {text}{suffix}', file=sys.stderr)"),
    (
        "import_records",
        "print('complete: every commit between the base and the tip has a valid receipt')",
    ),
    (
        "import_records",
        "print(f'{install(repo, oid, envelope)}: record {index} of {len(accepted)}')",
    ),
    ("main", "print(builder_release())"),
    ("main", "print(issue(request))"),
]
TRANSFER_WRITES = [
    ("main", "print('\\n'.join(report))"),
    ("main", "sys.stdout.fileno()"),
    ("main", "sys.stdout.flush()"),
    ("refuse", "print(line, file=sys.stderr)"),
]


@pytest.mark.parametrize(
    "path,old,new",
    [
        # Review 8: a stream passed to any other call is a write too.
        (
            "scripts/github_snapshot_transfer.py",
            "    print(line, file=sys.stderr)\n",
            "    print(line, file=sys.stderr)\n    traceback.print_stack(file=sys.stderr)\n",
        ),
        # Review 7: a stream used another way in an allowed function.
        ("scripts/github_snapshot_transfer.py", "sys.stdout.flush()", 'sys.stdout.write("x")'),
        # Review 6: a second print() in an allowed function.
        (
            "scripts/github_snapshot_transfer.py",
            '        print("\\n".join(report))\n',
            '        print("\\n".join(report))\n        print("extra")\n',
        ),
    ],
    ids=["stack-print", "flush-to-write", "extra-print"],
)
def test_a_mutated_write_site_is_caught(
    monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str
) -> None:
    """Each mutation a review used to slip a write past the check now fails it."""
    text = source(path)
    assert text.count(old) == 1, old
    monkeypatch.setitem(globals(), "source", lambda _path: text.replace(old, new))
    assert python_write_sites(path) != sorted(TRANSFER_WRITES)


def test_only_the_refusal_function_writes_to_the_terminal() -> None:
    """Derived from the sources: every terminal write lies in the one refusal function, or in
    the success report (builder `finish`, hook notices printed only with an approval, help)."""
    builder = source("scripts/github_snapshot.sh")
    assert terminal_writers("scripts/github_snapshot.sh", ("exec 8>&1 9>&2",)) == {
        "refusal_line",
        "finish",
        "awk 'NR == 1 { next } /^#/ { sub(/^# ?/, \"\"); print; next } { exit }' "
        '"$scripts_dir/github_snapshot.sh" >&8',
    }
    assert shell_refusal_functions(builder) >= {"refusal_line"}
    # From its first command after the work folder exists, stdout and stderr are captured.
    assert re.search(
        r'^work="\$\(mktemp [^\n]*\n^exec >"\$work/output" 2>"\$work/errors"$', builder, re.M
    )
    hook = source("scripts/hooks/pre-push")
    setup = (
        'if [ "${HEALTHOS_PRE_PUSH_CLEAN-}" = 1 ] && { : >&9; } 2>/dev/null; then :; '
        "else exec 9>&2; fi",
    )
    assert terminal_writers("scripts/hooks/pre-push", setup) == {"fail_line", "hook_print_notices"}
    assert re.search(r'^exec >>"\$hook_capture" 2>&1$', hook, re.M)
    # stderr: the one refusal function only.
    assert python_terminal_writers("scripts/github_snapshot_receipt.py", True) == {"emit"}
    assert python_terminal_writers("scripts/github_snapshot_transfer.py", True) == {"refuse"}
    # Any write at all (print(), sys.stdout, descriptors 1 and 2): those, plus the success
    # reports (`main`; the receipt import's per-record lines).
    assert python_terminal_writers("scripts/github_snapshot_receipt.py") == {
        "emit",
        "main",
        "import_records",
    }
    assert python_terminal_writers("scripts/github_snapshot_transfer.py") == {"refuse", "main"}
    # And by call site: an added print() anywhere, even in an allowed function, fails.
    assert python_write_sites("scripts/github_snapshot_receipt.py") == sorted(RECEIPT_WRITES)
    assert python_write_sites("scripts/github_snapshot_transfer.py") == sorted(TRANSFER_WRITES)


# --- 2a. the builder -------------------------------------------------------------------------


@dataclass
class Builder:
    repo: Repo
    home: Path
    tmp: Path
    env: dict[str, str] = field(default_factory=dict)
    cwd: Path | None = None
    script: str = "scripts/github_snapshot.sh"
    ledger_before: dict[str, tuple[int, int, int]] | None = None
    watched: str = "github-main"
    branch_before: str | None = None

    def run(self, *args: str, override: bool = True) -> subprocess.CompletedProcess[str]:
        self.ledger_before = ledger_files(self.repo)  # the ledger as the run finds it
        self.branch_before = exact_ref(self.repo.path, self.watched)  # and the exact branch
        extra = ("--override", f"notes/{S}.txt=main") if override else ()
        return subprocess.run(
            ["bash", str(self.repo.path / self.script), *args, *extra],
            cwd=self.cwd or self.repo.path,
            env={**self.repo.env, **self.env},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def stage(self, files: dict[str, bytes]) -> None:
        self.repo.git("config", "core.precomposeUnicode", "false")
        for path, data in files.items():
            blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=self.repo.path,
                env=self.repo.env,
                input=data,
                capture_output=True,
                check=True,
            ).stdout.decode()
            self.repo.git("update-index", "--add", "--cacheinfo", f"100644,{blob.strip()},{path}")
        self.repo.git("commit", "-q", "-m", f"{S} staged")


@pytest.fixture
def bw(branch_repo: Repo, tmp_path: Path) -> Builder:
    repo = branch_repo
    home = Path(repo.env["HOME"])
    sentinel_git(home)
    sentinel_scanner(home)
    # A private extension branch and a source file whose names, content and message hold S.
    repo.git("branch", f"eklenti/{S}", "eklenti/apple")
    repo.git("config", "--replace-all", "healthos.githubExtension", f"eklenti/{S}")
    repo.commit(f"{S} source change", {f"notes/{S}.txt": f"{S}\n"})
    return Builder(repo, home, tmp_path)


def b_conflict(w: Builder) -> subprocess.CompletedProcess[str]:
    w.repo.git("switch", "-q", f"eklenti/{S}")
    w.repo.commit(f"{S} ext", {"app/core.py": f"VALUE = '{S}'\n"})
    w.repo.git("switch", "-q", "main")
    w.repo.commit(f"{S} main", {"app/core.py": "VALUE = 2\n"})
    return w.run()


def b_python_missing(w: Builder) -> subprocess.CompletedProcess[str]:
    w.env["PATH"] = restricted_path(w.home, "python3")
    return w.run()


def b_gitleaks_missing(w: Builder) -> subprocess.CompletedProcess[str]:
    w.env["PATH"] = restricted_path(w.home, "gitleaks")
    return w.run()


def b_outside(w: Builder) -> subprocess.CompletedProcess[str]:
    w.cwd = w.tmp / "outside"
    w.cwd.mkdir()
    w.env["GIT_CEILING_DIRECTORIES"] = str(w.tmp)
    return w.run()


def b_heads(w: Builder) -> subprocess.CompletedProcess[str]:
    w.repo.commit(
        f"{S} migration",
        {f"migrations/versions/m9_{S}.py": MIGRATION.format(rev=f"{S}9", down='"0001"')},
    )
    return w.run()


def b_heads_unreadable(w: Builder) -> subprocess.CompletedProcess[str]:
    w.repo.git("rm", "-r", "-q", "migrations")
    w.repo.commit(f"{S} versions file", {"migrations/versions": f"{S}\n"})
    return w.run("--no-extensions")


def b_submodule(w: Builder) -> subprocess.CompletedProcess[str]:
    oid = w.repo.git("rev-parse", "HEAD")
    w.repo.git("update-index", "--add", "--cacheinfo", f"160000,{oid},{S}-sub")
    w.repo.git("commit", "-q", "-m", f"{S} gitlink")
    return w.run()


def b_unstorable(w: Builder) -> subprocess.CompletedProcess[str]:
    probe = w.tmp / "probe"
    probe.mkdir()
    try:
        (probe / os.fsdecode(b"name-\xff")).write_bytes(b"x")
        pytest.skip(
            "scan-directory-mismatch is NOT driven on this run: the volume holding the test "
            f"folder ({w.tmp}) stores a non-UTF-8 file name, and this refusal needs a volume "
            "that rejects one (APFS does; many Linux file systems do not)"
        )
    except OSError:
        pass
    blob = w.repo.git("hash-object", "-w", str(w.repo.path / "README.md"))
    subprocess.run(
        [
            b"git",
            b"update-index",
            b"--add",
            b"--cacheinfo",
            b"100644," + blob.encode() + b"," + S.encode() + b"-\xff.txt",
        ],
        cwd=w.repo.path,
        env=w.repo.env,
        check=True,
        capture_output=True,
    )
    w.repo.git("commit", "-q", "-m", f"{S} name")
    return w.run()


def b_timeout(w: Builder) -> subprocess.CompletedProcess[str]:
    checker = w.repo.path / "scripts/github_snapshot_checks.py"
    checker.write_text(checker.read_text().replace("SCAN_SECONDS = 900", "SCAN_SECONDS = 1"))
    (w.home / "scanner-mode").write_text("sleep")
    return w.run()


def b_checker_failed(w: Builder) -> subprocess.CompletedProcess[str]:
    (w.repo.path / "scripts/github_snapshot_checks.py").write_text(
        f"import sys\nprint('{S}', file=sys.stderr)\nsys.exit(7)\n"
    )
    return w.run()


def b_branch_appeared(w: Builder) -> subprocess.CompletedProcess[str]:
    fault(w.home, f"*update-ref --no-deref refs/heads/{S}-root *", 1)
    return w.run("--initial-root", "--branch", f"{S}-root")


def b_root_checked_out(w: Builder) -> subprocess.CompletedProcess[str]:
    w.repo.git("worktree", "add", "-q", "--orphan", "-b", f"{S}-root", str(w.tmp / "orphan"))
    return w.run("--initial-root", "--branch", f"{S}-root")


def held_by_bisect(repo: Repo, folder: Path) -> None:
    """A linked worktree that started a bisect on github-main and then detached (a midpoint)."""
    repo.git("worktree", "add", "-q", str(folder), "github-main")
    for args in (["bisect", "start"], ["switch", "-q", "--detach", "github-main"]):
        subprocess.run(["git", *args], cwd=folder, env=repo.env, check=True, capture_output=True)


def unreadable_rebase_state(repo: Repo, folder: Path) -> None:
    """A linked worktree whose rebase state cannot be read."""
    repo.git("worktree", "add", "-q", "--detach", str(folder), "github-main")
    found = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=folder,
        env=repo.env,
        check=True,
        capture_output=True,
        text=True,
    )
    state = Path(found.stdout.strip()) / "rebase-merge"
    state.mkdir()
    (state / "head-name").write_text(f"refs/heads/{S}\n")
    (state / "head-name").chmod(0)


def b_held(w: Builder) -> subprocess.CompletedProcess[str]:
    held_by_bisect(w.repo, w.tmp / f"{S}-held")
    return w.run()


def b_state_unreadable(w: Builder) -> subprocess.CompletedProcess[str]:
    unreadable_rebase_state(w.repo, w.tmp / f"{S}-held")
    return w.run()


def b_checked_out(w: Builder) -> subprocess.CompletedProcess[str]:
    w.repo.git("worktree", "add", "-q", str(w.tmp / "checked-out"), "github-main")
    return w.run()


def b_unexpected(w: Builder) -> subprocess.CompletedProcess[str]:
    """A command that fails outside any listed refusal (injected into this copy of the script)."""
    script = w.repo.path / w.script
    text = script.read_text()
    assert text.count('\nparent_tree=""\n') == 1
    script.write_text(text.replace('\nparent_tree=""\n', '\nfalse\nparent_tree=""\n'))
    return w.run()


def b_interrupted(w: Builder) -> subprocess.CompletedProcess[str]:
    """SIGTERM to the whole build while the scanner runs."""
    (w.home / "scanner-mode").write_text("sleep")
    process = subprocess.Popen(
        ["bash", str(w.repo.path / w.script), "--override", f"notes/{S}.txt=main"],
        cwd=w.repo.path,
        env={**w.repo.env, **w.env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    for _ in range(200):
        if (w.home / "scanner-started").exists():
            break
        time.sleep(0.1)
    os.killpg(process.pid, signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=30)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def b_ledger(w: Builder) -> subprocess.CompletedProcess[str]:
    common = Path(w.repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "healthos-snapshot-audit").write_text(f"{S}\n")
    return w.run()


def b_lock(w: Builder) -> subprocess.CompletedProcess[str]:
    common = Path(w.repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "healthos-snapshot-audit/builder.lock").mkdir(parents=True)
    return w.run()


def git_failure(pattern: str, status: int) -> Callable[[Builder], subprocess.CompletedProcess[str]]:
    def drive(w: Builder) -> subprocess.CompletedProcess[str]:
        fault(w.home, pattern, status)
        return w.run()

    return drive


def committed(
    files: dict[str, str], *args: str
) -> Callable[[Builder], subprocess.CompletedProcess[str]]:
    def drive(w: Builder) -> subprocess.CompletedProcess[str]:
        w.repo.commit(f"{S} fixture", files)
        return w.run(*args)

    return drive


def configured(
    *settings: tuple[str, ...], args: tuple[str, ...] = ()
) -> Callable[[Builder], subprocess.CompletedProcess[str]]:
    def drive(w: Builder) -> subprocess.CompletedProcess[str]:
        for setting in settings:
            w.repo.git("config", *setting)
        return w.run(*args)

    return drive


def with_env(**env: str) -> Callable[[Builder], subprocess.CompletedProcess[str]]:
    def drive(w: Builder) -> subprocess.CompletedProcess[str]:
        w.env.update(env)
        return w.run()

    return drive


BUILDER_DRIVERS: dict[str, Callable[[Builder], Any]] = {
    "work-folder": with_env(TMPDIR=f"/nonexistent/{S}"),
    "not-a-repository": b_outside,
    "python3-missing": b_python_missing,
    "bad-argument": lambda w: w.run(f"--{S}"),
    "setting-unreadable": git_failure("*config --get healthos.sourceBranch*", 3),
    "setting-has-control-characters": configured(("healthos.sourceBranch", f"{S}\tx")),
    "no-exclusions": configured(("--unset-all", "healthos.githubExclude")),
    "no-identity": configured(("--unset", "healthos.githubAuthorName")),
    "unknown-source": lambda w: w.run("--source", f"{S}-missing"),
    "unknown-branch": lambda w: w.run("--branch", f"{S}-missing"),
    "branch-symbolic": lambda w: (
        w.repo.git("symbolic-ref", f"refs/heads/{S}-symbolic", "refs/heads/github-main"),
        w.run("--branch", f"{S}-symbolic"),
    )[1],
    "initial-root-branch-exists": lambda w: w.run("--initial-root"),
    "extension-missing": configured(("--add", "healthos.githubExtension", f"eklenti/{S}-gone")),
    "extension-conflict": b_conflict,
    "extension-merge-failed": git_failure("* merge-tree *", 2),
    "git-read-failed": git_failure("* ls-files *", 128),
    "override-invalid": lambda w: w.run("--override", f"{S}-no-equals"),
    "override-not-found": lambda w: w.run("--override", f"{S}-absent.txt=main"),
    "excluded-path-reintroduced": lambda w: w.run("--override", "notes/maintainer-log.md=main"),
    "alembic-heads": b_heads,
    "alembic-check-failed": b_heads_unreadable,
    "changelog-unusable": committed({"CHANGELOG.md": f"# {S}\n"}),
    "message-rejected": lambda w: w.run("-m", f"Release {S} abc1234"),
    "colliding-paths": lambda w: (
        w.stage({"docs/Guide.md": f"{S}\n".encode(), "docs/guide.md": b"two\n"}) or w.run()
    ),
    "forbidden-pattern-invalid": configured(("healthos.githubForbidPattern", f"[{S}")),
    "forbidden-pattern": committed({f"notes/private-host-fixture-{S}.txt": f"{S}\n"}),
    "data-setting-invalid": configured(("healthos.githubDataJsonLimit", "0")),
    "data-files": committed({f"exports/{S}.csv": f"{S},1\n"}),
    "locations": committed({f"docs/{S}.md": f"{S} {LAT}, {LON}\n"}),
    "submodule-in-tree": b_submodule,
    "scan-directory-mismatch": b_unstorable,
    "gitleaks-missing": b_gitleaks_missing,
    "gitleaks-rejected": lambda w: (w.home / "scanner-mode").write_text("reject") and w.run(),
    "gitleaks-timeout": b_timeout,
    "checker-failed": b_checker_failed,
    "reference-search-failed": git_failure("* grep -n *", 2),
    "excluded-references": committed({"README.md": f"See maintainer-log.md {S}\n"}),
    "builder-locked": b_lock,
    "ledger-unusable": b_ledger,
    "branch-moved": git_failure("* update-ref --no-deref refs/heads/github-main *", 1),
    "branch-appeared": b_branch_appeared,
    "initial-root-checked-out": b_root_checked_out,
    "branch-checked-out": b_checked_out,
    "branch-in-use": b_held,
    "worktree-state-unreadable": b_state_unreadable,
    "receipt-issuance-failed": configured(("--unset", "healthos.snapshotSigningKey")),
    "interrupted": b_interrupted,
    "unexpected-failure": b_unexpected,
}
# The number each driven refusal must print in its {n} places (codes without {n} are absent).
BUILDER_NUMBERS = {
    "extension-missing": 2,  # the second healthos.githubExtension entry
    "extension-conflict": 1,
    "extension-merge-failed": 1,
    "override-invalid": 1,  # the first --override
    "override-not-found": 1,
    "excluded-path-reintroduced": 1,
    "alembic-heads": 2,
    "colliding-paths": 1,  # docs/guide.md lands on the file of docs/Guide.md
    "forbidden-pattern": 1,
    "data-files": 1,
    "locations": 1,
    "excluded-references": 2,  # the file name and, as a whole word, its stem
}
# From the lock on, a refusal reports the branch and the ledger as read back; before it, nothing.
BUILDER_STATES = {
    "branch-moved": ["branch-at-start", "ledger-changed"],  # the receipt was stored first
    "branch-appeared": ["branch-absent", "ledger-changed"],
    "initial-root-checked-out": ["branch-absent", "ledger-unchanged"],
    "branch-checked-out": ["branch-at-start", "ledger-unchanged"],  # before issuance
    "branch-in-use": ["branch-at-start", "ledger-unchanged"],
    "worktree-state-unreadable": ["branch-at-start", "ledger-unchanged"],
    "receipt-issuance-failed": ["branch-at-start", "ledger-unchanged"],
}
BUILDER_BRANCHES = {
    "branch-appeared": f"{S}-root",
    "initial-root-checked-out": f"{S}-root",
    "branch-symbolic": f"{S}-symbolic",
}
# Each refusal's exit status, written out here rather than read from the builder's own table:
# 1 for a publication check that rejected the tree or the message, 2 for everything else.
BUILDER_STATUSES = {
    code: 1
    for code in (
        "excluded-path-reintroduced",
        "message-rejected",
        "colliding-paths",
        "forbidden-pattern",
        "data-files",
        "locations",
        "submodule-in-tree",
        "scan-directory-mismatch",
        "gitleaks-rejected",
        "excluded-references",
    )
}


def ledger_files(repo: Repo) -> dict[str, tuple[int, int, int]]:
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    ledger = common / "healthos-snapshot-audit"
    if not ledger.is_dir():
        return {}
    return {
        str(path): (info.st_ino, info.st_size, info.st_mtime_ns)
        for path in ledger.rglob("*")
        if path.is_file()
        for info in [path.lstat()]
    }


def check_builder_states(states: list[str], before: str, after: str) -> None:
    """Each printed state is what the exact branch ref is (`exact_ref`, read with the real Git)."""
    for state in states:
        if state == "branch-at-start":
            assert after == before, (state, before, after)
        elif state == "branch-absent":
            assert after == "absent", (state, after)
        elif state == "branch-symbolic":
            assert after == "symbolic", (state, after)
        elif state in ("branch-at-new", "branch-elsewhere"):
            assert after != before and after not in ("absent", "symbolic"), (state, after)


# The drivers that take read access away with a file mode. Root reads a file whatever its mode,
# so as root they cannot refuse anything; the hosted non-root job (ci.yml) runs them.
UNREADABLE_BY_MODE = {
    "builder": {"worktree-state-unreadable"},
    "receipt": {"record-unconfirmed"},
    "transfer": {
        "ledger-receipt-unreadable",
        "staged-unreadable",
        "unexpected-failure",  # an unlistable transfer directory
        "worktree-state-unreadable",
    },
}


def skip_unreadable_as_root(program: str, code: str) -> None:
    if os.geteuid() == 0 and code in UNREADABLE_BY_MODE[program]:
        pytest.skip("root reads a file whatever its mode")


@pytest.mark.parametrize("code", sorted(builder_table()))
def test_every_builder_refusal_prints_one_listed_line_and_nothing_private(
    bw: Builder, code: str
) -> None:
    assert code in BUILDER_DRIVERS, f"no driver for the builder refusal {code}"
    skip_unreadable_as_root("builder", code)
    branch = BUILDER_BRANCHES.get(code, "github-main")
    bw.watched = branch
    before = exact_ref(bw.repo.path, branch)
    ledger = ledger_files(bw.repo)
    result = BUILDER_DRIVERS[code](bw)
    if bw.branch_before is not None:
        before = bw.branch_before  # what the run found, after the driver's own setup
    status = BUILDER_STATUSES.get(code, 2)
    assert builder_table()[code][0] == status, "the table and the expected status disagree"
    assert refused(
        result, "github_snapshot", code, status=status, numbers=[BUILDER_NUMBERS.get(code)]
    )
    no_sentinel(result)
    states = printed_states("github_snapshot", result.stderr)
    assert states == BUILDER_STATES.get(code, []), states
    check_builder_states(states, before, exact_ref(bw.repo.path, branch))
    if bw.ledger_before is not None:
        ledger = bw.ledger_before
    if "ledger-unchanged" in states:
        assert ledger_files(bw.repo) == ledger
    if "ledger-changed" in states:
        assert ledger_files(bw.repo) != ledger
    assert exact_ref(bw.repo.path, branch) == before


# --- 2b. the pre-push hook -----------------------------------------------------------------------


@dataclass
class Hook:
    repo: Repo
    home: Path
    tmp: Path

    @property
    def hook(self) -> Path:
        return self.repo.path / "scripts/hooks/pre-push"

    def edit(self, old: str, new: str) -> None:
        text = self.hook.read_text()
        assert text.count(old) >= 1, old
        self.hook.write_text(text.replace(old, new, 1))

    def snapshot(self, version: str | None = None) -> tuple[str, str]:
        """A receipted, gated snapshot on the advertised base: the update and its commit."""
        base = self.repo.git("rev-parse", "main")
        tree = f"{base}^{{tree}}"
        if version is not None:
            self.repo.git("switch", "-q", "--detach", base)
            self.repo.commit(
                f"{S} version", {"pyproject.toml": f'[project]\nversion = "{version}"\n'}
            )
            tree = "HEAD^{tree}"
        oid = self.repo.git("commit-tree", tree, "-p", base, "-m", f"{S} snapshot")
        self.repo.git("update-ref", "refs/heads/github-main", oid)
        record_gate(self.repo, oid)
        record_snapshot(self.repo, oid)
        return f"refs/heads/github-main {oid} refs/heads/main {base}\n", oid

    def push(self, update: str, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return push(self.repo, update, *args, timeout=120, **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def hw(repo: Repo, tmp_path: Path) -> Hook:
    home = Path(repo.env["HOME"])
    git_shim(repo, GIT_SENTINEL)
    sentinel_scanner(home)
    # A private branch whose name holds S, holding a private commit.
    repo.git("branch", f"{S}-private", "eklenti/x")
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    return Hook(repo, home, tmp_path)


def private_line(w: Hook) -> str:
    return f"refs/heads/eklenti/x {w.repo.git('rev-parse', 'eklenti/x')} refs/heads/x {ZERO}\n"


def h_fault(
    pattern: str, status: int, *, snapshot: bool = True, url: str | None = None
) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        update = w.snapshot()[0] if snapshot else private_line(w)
        fault(w.home, pattern, status)
        return w.push(update) if url is None else w.push(update, "mirror", url)

    return drive


def h_scanner(
    mode: str, *, tag: bool = False
) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        if tag:
            update, oid = w.snapshot("9.0.0")
            w.repo.git("tag", "-a", "-m", f"{S} annotation", "v9.0.0", oid)
            tag_oid = w.repo.git("rev-parse", "refs/tags/v9.0.0")
            update = f"refs/tags/v9.0.0 {tag_oid} refs/tags/v9.0.0 {ZERO}\n"
        else:
            update = w.snapshot()[0]
        (w.home / "scanner-mode").write_text(mode)
        return w.push(update)

    return drive


def h_ssh(
    output: str, *, sleep: bool = False, status: int = 0
) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    """A listed private SSH target whose `ssh -G` lookup answers `output`."""

    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        url = f"ssh://{S}.example.invalid/x.git"
        w.repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
        ssh = w.home / "fake-ssh"
        body = "sleep 30\n" if sleep else f"printf '%s' '{output}'\necho '{S}' >&2\nexit {status}\n"
        ssh.write_text("#!/bin/sh\n" + body)
        ssh.chmod(0o755)
        w.repo.env["GIT_SSH_COMMAND"] = str(ssh)
        oid = w.repo.git("rev-parse", "eklenti/x")
        return w.push(f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n", "mirror", url)

    return drive


def h_listing(body: str) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        update = w.snapshot()[0]
        git_shim(
            w.repo,
            GIT_SENTINEL + '\nif [ "$1" = ls-remote ] && [ "$2" = -- ]; then\n' + body + "\nfi",
        )
        return w.push(update)

    return drive


def h_tag(setup: Callable[[Hook], str]) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        return w.push(setup(w))

    return drive


def tag_line(oid: str, remote: str = ZERO, name: str = "v9.0.0") -> str:
    return f"refs/tags/{name} {oid} refs/tags/{name} {remote}\n"


def h_version_unreadable(w: Hook) -> str:
    # The fixture's tree has no pyproject.toml.
    oid = w.repo.git("commit-tree", "main^{tree}", "-p", "main", "-m", f"{S} no project")
    w.repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(w.repo, oid)
    return tag_line(oid)


def h_version_mismatch(w: Hook) -> str:
    _, oid = w.snapshot(f"9.0.0-{S}")
    return tag_line(oid)


def h_notes_missing(w: Hook) -> str:
    w.repo.git("switch", "-q", "--detach", "main")
    w.repo.commit(
        f"{S} notes",
        {
            "pyproject.toml": '[project]\nversion = "9.0.0"\n',
            f"docs/release-notes/v{S}.md": f"{S}\n",
        },
    )
    oid = w.repo.git("rev-parse", "HEAD")
    w.repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(w.repo, oid)
    return tag_line(oid)


def h_notes_unreadable(w: Hook) -> str:
    _, oid = w.snapshot("9.0.0")
    fault(w.home, "* ls-tree * -- docs/release-notes *", 128)
    return tag_line(oid)


def h_tag_off_branch(w: Hook) -> str:
    _, oid = w.snapshot("9.0.0")
    w.repo.git("update-ref", "refs/heads/github-main", "main")
    return tag_line(oid)


def h_not_a_commit(w: Hook) -> str:
    """A release tag that names a tree; without private refs the ancestry walk does not see it."""
    tree = w.repo.git("rev-parse", "main^{tree}")
    w.repo.git("switch", "-q", "--detach")
    refs = w.repo.git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").split()
    for ref in refs:
        if ref != "refs/heads/github-main":
            w.repo.git("update-ref", "-d", ref)
    return tag_line(tree)


def h_supervisor(body: str) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        update = w.snapshot()[0]
        text = w.hook.read_text()
        start = text.index("HOOK_SUPERVISOR='\n") + len("HOOK_SUPERVISOR='\n")
        w.hook.write_text(text[:start] + body + text[text.index("\n'\n", start) :])
        return w.push(update)

    return drive


def h_unknown_environment(w: Hook) -> subprocess.CompletedProcess[str]:
    w.repo.env.update(HEALTHOS_PRE_PUSH_CLEAN="1", ZZ_UNKNOWN_FIXTURE=S)
    return w.push(w.snapshot()[0])


def h_python(w: Hook) -> subprocess.CompletedProcess[str]:
    broken = w.home / "broken-python3"
    broken.write_text(f"#!/bin/sh\necho {S} >&2\nexit 1\n")
    broken.chmod(0o755)
    w.edit("PYTHON=/usr/bin/python3", f"PYTHON={broken}")
    return w.push(w.snapshot()[0])


def h_no_git(w: Hook) -> subprocess.CompletedProcess[str]:
    empty = w.home / "empty"
    empty.mkdir()
    text = w.hook.read_text()
    w.hook.write_text(re.sub(r"^HOOK_PATH=.*$", f"HOOK_PATH={empty}", text, flags=re.M))
    return w.push(w.snapshot()[0])


def h_no_approval(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    (w.repo.path / "scripts/github_snapshot_receipt.py").write_text(
        f"import sys\nprint('{S}', file=sys.stderr)\nraise SystemExit(0)\n"
    )
    return w.push(update)


def h_deadline(w: Hook) -> subprocess.CompletedProcess[str]:
    w.edit("HOOK_SECONDS=600", "HOOK_SECONDS=2")
    return h_scanner("sleep")(w)


def h_directory_stdin(w: Hook) -> subprocess.CompletedProcess[str]:
    folder = os.open(w.repo.path, os.O_RDONLY)  # a directory as standard input
    try:
        return subprocess.run(
            ["bash", "scripts/hooks/pre-push", "public", f"git@github.com:{S}/x.git"],
            stdin=folder,
            cwd=w.repo.path,
            env=w.repo.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    finally:
        os.close(folder)


def h_too_large(w: Hook) -> subprocess.CompletedProcess[str]:
    return w.push(f"{S} " * (17 * 1024 * 1024 // 12))


def h_unexpected(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    w.edit('receipt_request=""\n', f'echo "{S}"; exit 7\nreceipt_request=""\n')
    return w.push(update)


def h_no_channel(w: Hook) -> subprocess.CompletedProcess[str]:
    known = {
        "HOME": w.repo.env["HOME"],
        "PATH": f"{w.home / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "LC_ALL": "C",
        "LANG": "C",
        "TMPDIR": w.repo.env["TMPDIR"],
        "FIXTURE_GIT": w.repo.env["FIXTURE_GIT"],
        "HEALTHOS_PRE_PUSH_CLEAN": "1",
    }
    oid = w.repo.git("rev-parse", "eklenti/x")
    return subprocess.run(
        ["/bin/bash", "-p", "scripts/hooks/pre-push", "mirror", PRIVATE_URL],
        input=f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n",
        cwd=w.repo.path,
        env=known,
        capture_output=True,
        text=True,
        check=False,
    )


def h_unknown_exemption(w: Hook) -> subprocess.CompletedProcess[str]:
    w.edit("|| hook_exempt no-updates", f"|| hook_exempt {S}")
    return w.push("")


def h_capture(w: Hook) -> subprocess.CompletedProcess[str]:
    w.repo.env["TMPDIR"] = f"/nonexistent/{S}"
    return w.push(w.snapshot()[0])


def h_object_directory(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    w.repo.env["GIT_OBJECT_DIRECTORY"] = ".git/objects"
    return w.push(update)


def h_alternates(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    w.repo.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = f"{S}-alternate"
    return w.push(update)


def shared_copy(w: Hook, policy: bool) -> Path:
    folder = w.tmp / "shared-version"
    folder.mkdir()
    shutil.copy(w.hook, folder / "pre-push")
    if policy:
        (folder / "gitleaks.toml").write_text("[extend]\nuseDefault = true\n")
        (folder / "gitleaksignore").write_text("")
    return folder / "pre-push"


def h_shared(policy: bool) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    def drive(w: Hook) -> subprocess.CompletedProcess[str]:
        update = w.snapshot()[0]
        hook = shared_copy(w, policy)
        if policy:
            fault(w.home, "* rev-parse --absolute-git-dir *", 128)
        return subprocess.run(
            ["bash", str(hook), "--shared", "public", "git@github.com:owner/project.git"],
            input=update,
            cwd=w.repo.path,
            env=w.repo.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    return drive


def h_stdin(text: str) -> Callable[[Hook], subprocess.CompletedProcess[str]]:
    return lambda w: w.push(text)


def h_private_commits(w: Hook) -> subprocess.CompletedProcess[str]:
    oid = w.repo.git("rev-parse", f"{S}-private")
    w.repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(w.repo, oid)
    return w.push(f"refs/heads/github-main {oid} refs/heads/main {ZERO}\n")


def h_receive_pack(w: Hook) -> subprocess.CompletedProcess[str]:
    w.repo.git("remote", "add", "mirror", PRIVATE_URL)
    w.repo.git("config", "remote.mirror.receivepack", f"{S}-receive-pack")
    oid = w.repo.git("rev-parse", "eklenti/x")
    return w.push(f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n", "mirror", PRIVATE_URL)


def h_git_ssh(w: Hook) -> subprocess.CompletedProcess[str]:
    url = f"ssh://{S}.example.invalid/x.git"
    w.repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    w.repo.env["GIT_SSH"] = str(w.home / f"{S}-ssh")
    oid = w.repo.git("rev-parse", "eklenti/x")
    return w.push(f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n", "mirror", url)


def h_exec_path(w: Hook) -> subprocess.CompletedProcess[str]:
    folder = w.tmp / f"{S}-exec"
    folder.mkdir()
    w.repo.env["GIT_EXEC_PATH"] = str(folder)
    return w.push(w.snapshot()[0])


def h_receipts(w: Hook) -> subprocess.CompletedProcess[str]:
    update, oid = w.snapshot()
    store_path(w.repo, oid).unlink()
    return w.push(update)


def h_ci(w: Hook) -> subprocess.CompletedProcess[str]:
    update, oid = w.snapshot()
    common = Path(w.repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "healthos-ci-gate" / oid).unlink()
    return w.push(update)


def h_ci_mismatch(w: Hook) -> subprocess.CompletedProcess[str]:
    update, oid = w.snapshot()
    common = Path(w.repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "healthos-ci-gate" / oid).write_text(f"tree {'1' * 40}\n")
    return w.push(update)


def h_ancestry_unreadable(w: Hook) -> str:
    _, oid = w.snapshot("9.0.0")
    fault(w.home, "* merge-base --is-ancestor *", 128)
    return tag_line(oid)


def h_verifier_missing(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    (w.repo.path / "scripts/github_snapshot_receipt.py").unlink()
    return w.push(update)


def h_no_gitleaks(w: Hook) -> subprocess.CompletedProcess[str]:
    update = w.snapshot()[0]
    (w.home / "bin/gitleaks").unlink()
    return w.push(update)


def h_remote_base(w: Hook) -> subprocess.CompletedProcess[str]:
    update, oid = w.snapshot()
    return w.push(f"refs/heads/github-main {oid} refs/heads/main {'1' * 40}\n")


HOOK_DRIVERS: dict[str, Callable[[Hook], subprocess.CompletedProcess[str]]] = {
    "environment-unknown": h_unknown_environment,
    "python-unusable": h_python,
    "git-missing": h_no_git,
    "supervisor-failed": h_supervisor(f'import sys\nprint("{S}", file=sys.stderr)\nsys.exit(9)'),
    "no-approval": h_no_approval,
    "deadline-exceeded": h_deadline,
    "ref-list-unreadable": h_directory_stdin,
    "ref-list-too-large": h_too_large,
    "checks-ended-unexpectedly": h_scanner("kill-parent"),
    "unexpected-failure": h_unexpected,
    "no-approval-channel": h_no_channel,
    "unknown-exemption": h_unknown_exemption,
    "capture-unavailable": h_capture,
    "object-directory-relative": h_object_directory,
    "alternates-relative": h_alternates,
    "shared-copy-incomplete": h_shared(policy=False),
    "git-dir-unreadable": h_shared(policy=True),
    "ref-list-invalid": h_stdin(f"refs/heads/{S} \0 x\n"),
    "ref-list-incomplete": h_stdin(f"refs/heads/github-main {'1' * 40} refs/heads/main {'2' * 40}"),
    "ref-record-invalid": h_stdin(f"{S} garbage\n"),
    "private-ssh-unverifiable": h_git_ssh,
    "private-ssh-timeout": h_ssh("", sleep=True),
    "private-ssh-too-large": h_ssh("x" * 70000),
    "private-ssh-failed": h_ssh("", status=1),
    "private-ssh-proxy": h_ssh(f"hostname {S}.example.invalid\nproxycommand {S}\n"),
    "private-ssh-no-hostname": h_ssh(f"user {S}\n"),
    "private-list-unreadable": h_fault(
        "*--get-all healthos.privatePushUrl*", 3, snapshot=False, url=PRIVATE_URL
    ),
    "private-receivepack": h_receive_pack,
    "unknown-target": lambda w: w.push("", "mirror", f"https://{S}.example.invalid/x.git"),
    "shallow": h_fault("* rev-parse --is-shallow-repository *", 128),
    "exec-path": h_exec_path,
    "ancestry-unreadable": h_fault("* for-each-ref *", 128),
    "private-commits": h_private_commits,
    "listing-unusable": h_fault("* ls-remote --get-url *", 128),
    "listing-timeout": h_listing("  sleep 30"),
    "listing-too-large": h_listing("  head -c 1100000 /dev/zero | tr '\\0' 'x'; exit 0"),
    "listing-failed": h_listing(f"  echo {S} >&2; exit 1"),
    "listing-malformed": h_listing(f"  echo '{S}'; exit 0"),
    "ref-not-allowed": lambda w: w.push(
        f"refs/heads/{S} {w.repo.git('rev-parse', 'main')} refs/heads/{S} {ZERO}\n"
    ),
    "not-a-commit": h_tag(h_not_a_commit),
    "ci-receipt-missing": h_ci,
    "ci-receipt-mismatch": h_ci_mismatch,
    "tag-ancestry-unreadable": h_tag(h_ancestry_unreadable),
    "tag-exists": h_tag(lambda w: tag_line(w.snapshot("9.0.0")[1], remote="1" * 40)),
    "version-unreadable": h_tag(h_version_unreadable),
    "version-mismatch": h_tag(h_version_mismatch),
    "notes-unreadable": h_tag(h_notes_unreadable),
    "notes-missing": h_tag(h_notes_missing),
    "tag-off-branch": h_tag(h_tag_off_branch),
    "gitleaks-missing": h_no_gitleaks,
    "remote-base-missing": h_remote_base,
    "gitleaks-rejected": h_scanner("reject"),
    "annotation-unreadable": h_scanner("reject-stdin", tag=True),
    "verifier-missing": h_verifier_missing,
    "receipts-invalid": h_receipts,
}


# The entry point refuses with 1; the one driver that starts the checked run itself gets its 3.
HOOK_STATUSES = {"no-approval-channel": 3}
HOOK_NUMBERS = {
    "private-commits": 1,  # the one private commit on eklenti/x
    "not-a-commit": 1,
    "ci-receipt-missing": 1,
    "ci-receipt-mismatch": 1,
    "version-unreadable": 1,
    "version-mismatch": 1,
}


@pytest.mark.parametrize("code", sorted(hook_table()))
def test_every_hook_refusal_prints_one_listed_line_and_nothing_private(hw: Hook, code: str) -> None:
    """Every driver calls the hook directly, as Git would: no `git push` lines are allowed."""
    assert code in HOOK_DRIVERS, f"no driver for the hook refusal {code}"
    result = HOOK_DRIVERS[code](hw)
    status = HOOK_STATUSES.get(code, 1)
    assert refused(result, "pre-push", code, status=status, numbers=[HOOK_NUMBERS.get(code)])
    no_sentinel(result)


# --- 2c. the receipt tool -----------------------------------------------------------------------


@dataclass
class Tool:
    clone: Repo
    home: Path
    tmp: Path
    key: Path
    trust: Path
    oids: list[str]
    store_before: dict[str, tuple[int, int, int]] | None = None
    store_dir: Path | None = None  # found once, so a Git fault set up by a driver cannot hide it

    def run(
        self, *args: str, stdin: str | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        self.store_before = store_files(self)  # the store as the run finds it
        return subprocess.run(
            ["python3", "-I", str(self.clone.path / "scripts/github_snapshot_receipt.py"), *args],
            cwd=self.clone.path,
            env={**self.clone.env, **env},
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def record(self, oid: str, folder: str = "records", **changes: object) -> Path:
        directory = self.tmp / folder
        directory.mkdir(exist_ok=True)
        path = directory / f"{S}-{oid[:8]}-{len(list(directory.iterdir()))}.json"
        payload = receipts.encode_payload(payload_for(self.clone, oid, **changes))
        path.write_bytes(envelope_for(self.key, payload))
        return path

    def store(self, oid: str, **changes: object) -> Path:
        payload = receipts.encode_payload(payload_for(self.clone, oid, **changes))
        return write_record(self.clone, oid, envelope_for(self.key, payload))


@pytest.fixture
def tw(tmp_path: Path) -> Tool:
    builder = enroll(tmp_path / "keys")
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    sentinel_git(home)
    sentinel_scanner(home)  # the audit records a scanner the tool runs; never the host's own
    clone = Repo(tmp_path / "clone", home)
    clone.env["PATH"] = f"{home / 'bin'}:{clone.env['PATH']}"
    clone.path.mkdir()
    clone.git("-c", "init.defaultBranch=main", "init", "-q")
    for key, value in {"user.name": S, "user.email": f"{S}@example.invalid"}.items():
        clone.git("config", key, value)
    configure(clone, builder)
    install_stand_in(clone.path / "scripts/github_snapshot_receipt.py")
    oids = []
    for number in range(3):
        clone.commit(f"{S} snapshot {number}", {f"{S}.md": f"{S} {number}\n"})
        oids.append(clone.git("rev-parse", "HEAD"))
    tool = Tool(clone, home, tmp_path, builder.key, builder.trust, oids)
    tool.store_dir = store_path(clone, oids[-1]).parent
    return tool


ToolDriver = Callable[[Tool], "tuple[subprocess.CompletedProcess[str], list[str]]"]


def per_commit(code: str, change: Callable[[Tool], None]) -> ToolDriver:
    def drive(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        change(w)
        return w.run("verify", w.oids[-1]), [code, "receipts-invalid"]

    return drive


def signed(**changes: object) -> Callable[[Tool], None]:
    return lambda w: (w.store(w.oids[-1], **changes), None)[1]


def t_unreadable(w: Tool) -> None:
    path = store_path(w.clone, w.oids[-1])
    path.parent.mkdir(parents=True, exist_ok=True)
    for folder in (path.parent, path.parent.parent, path.parent.parent.parent):
        folder.chmod(0o700)
    path.mkdir()


def t_malformed(w: Tool) -> None:
    write_record(w.clone, w.oids[-1], f'{{"{S}":1}}\n'.encode())


def t_stranger(w: Tool) -> None:
    stranger = enroll(w.tmp / "stranger", name="stranger")
    payload = receipts.encode_payload(payload_for(w.clone, w.oids[-1]))
    write_record(w.clone, w.oids[-1], envelope_for(stranger.key, payload))


def t_other_commit(w: Tool) -> None:
    w.store(w.oids[0])
    store_path(w.clone, w.oids[-1]).write_bytes(store_path(w.clone, w.oids[0]).read_bytes())


def program(w: Tool, name: str, body: str) -> Path:
    path = w.home / name
    path.write_text(f"#!/bin/sh\necho {S} >&2\n{body}\n")
    path.chmod(0o755)
    return path


def t_signature_timeout(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    w.store(w.oids[-1])
    keygen = program(
        w,
        "sleepy-keygen",
        f'[ "$1 $2" = "-Y verify" ] && exec sleep 30\nexec {receipts.SSH_KEYGEN} "$@"',
    )
    result = w.run("verify", w.oids[-1], FIXTURE_SSH_KEYGEN=str(keygen), FIXTURE_DEADLINE="1")
    return result, ["signature-timeout", "receipts-invalid"]


def t_verifier_unsafe(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    w.store(w.oids[-1])
    own = program(w, "own-keygen", "exit 0")
    # Root's own program is root's: run as root, it goes to another user first.
    with owned_by_another_user(own):
        result = w.run("verify", w.oids[-1], FIXTURE_SSH_KEYGEN_PATH=str(own))
    return result, ["verifier-unsafe", "receipts-invalid"]


def t_object_format(w: Tool) -> None:
    w.store(w.oids[-1], object_format="sha256", commit="a" * 64, tree="b" * 64, parents=())


def t_fault(pattern: str, status: int, *args: str, deadline: bool = False) -> ToolDriver:
    def drive(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        fault(w.home, pattern, status)
        env = {"FIXTURE_DEADLINE": "1"} if deadline else {}
        return w.run(*args, **env), []

    return drive


def t_trust(change: Callable[[Tool], object], code: str) -> ToolDriver:
    def drive(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        w.store(w.oids[-1])
        change(w)
        return w.run("verify", w.oids[-1]), [code]

    return drive


def t_import(setup: Callable[[Tool], list[str]], code: str) -> ToolDriver:
    def drive(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        return w.run("import", *setup(w)), [code]

    return drive


def audit_record(w: Tool, *, message: bytes = b"m", scanner: str = "gitleaks") -> list[str]:
    tree = w.clone.git("rev-parse", "HEAD^{tree}")
    lines = [
        f"audit {name} {next(iter(sorted(allowed)))} {tree}" for name, allowed in receipts.AUDITS
    ]
    lines += [
        f"scanner {tree} {shutil.which(scanner, path=w.clone.env['PATH']) or scanner}",
        f"message {tree} {hashlib.sha256(message).hexdigest()}",
    ]
    outcomes = w.tmp / f"{S}-outcomes"
    outcomes.write_text("\n".join(lines) + "\n")
    message_file = w.tmp / f"{S}-message"
    message_file.write_bytes(message)
    return [
        "issue",
        "--tree",
        tree,
        "--parent",
        w.oids[-1],
        "--message-file",
        str(message_file),
        "--outcomes",
        str(outcomes),
    ]


def t_issue(prepare: Callable[[Tool], list[str]], code: str, **env: str) -> ToolDriver:
    def drive(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        return w.run(*prepare(w), **env), [code]

    return drive


def t_scanner_version(w: Tool) -> list[str]:
    args = audit_record(w)
    broken = program(w, "gitleaks-broken", "exit 3")
    outcomes = Path(args[-1])
    outcomes.write_text(
        re.sub(r"^scanner (\S+) .*$", rf"scanner \1 {broken}", outcomes.read_text(), flags=re.M)
    )
    return args


def t_commit_differs(w: Tool) -> list[str]:
    """`commit-tree` answers with another commit: the read-back finds the wrong tree."""
    args = audit_record(w)
    git_answers(w, "commit-tree", w.oids[0])
    return args


def t_grafted(w: Tool) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    info = w.clone.path / ".git/info"
    info.mkdir(exist_ok=True)
    (info / "grafts").write_text(f"{w.oids[-1]}\n")
    return w.run("check-push", stdin=f"push {w.oids[-1]}\n"), ["shallow-or-grafted"]


def signers_folder(w: Tool) -> None:
    (w.trust / "allowed_signers").unlink()
    (w.trust / "allowed_signers").mkdir()


def broken_audit_record(w: Tool) -> list[str]:
    args = audit_record(w)
    Path(args[-1]).write_text(f"{S} line\n")
    return args


RECEIPT_DRIVERS: dict[str, ToolDriver] = {
    "receipt-missing": per_commit("receipt-missing", lambda w: None),
    "receipt-unreadable": per_commit("receipt-unreadable", t_unreadable),
    "receipt-malformed": per_commit("receipt-malformed", t_malformed),
    "signature-invalid": per_commit("signature-invalid", t_stranger),
    "signature-timeout": t_signature_timeout,
    "verifier-unsafe": t_verifier_unsafe,
    "issuer-mismatch": per_commit("issuer-mismatch", signed(issuer="SHA256:" + "A" * 43)),
    "policy-not-enrolled": per_commit("policy-not-enrolled", signed(policy=f"{S}-policy")),
    "builder-not-enrolled": per_commit(
        "builder-not-enrolled", signed(builder="sha256:" + "1" * 64)
    ),
    "object-format-differs": per_commit("object-format-differs", t_object_format),
    "receipt-other-commit": per_commit("receipt-other-commit", t_other_commit),
    "tree-differs": per_commit("tree-differs", signed(tree="1" * 40)),
    "parents-differ": per_commit("parents-differ", signed(parents=("2" * 40,))),
    "receipts-invalid": per_commit("receipt-missing", lambda w: None),
    "commits-unreadable": lambda w: (
        w.run(
            "import", "--tip", w.clone.git("rev-parse", "HEAD^{tree}"), str(w.record(w.oids[-1]))
        ),
        ["commits-unreadable"],
    ),
    "pushed-unreadable": lambda w: (
        w.run("check-push", stdin=f"push {'3' * 40}\n"),
        ["pushed-unreadable"],
    ),
    "enumerate-failed": lambda w: (
        fault(w.home, "* rev-list --stdin *", 128),
        (w.run("check-push", stdin=f"push {w.oids[-1]}\n"), ["enumerate-failed"]),
    )[1],
    "request-invalid": lambda w: (w.run("verify", f"--{S}"), ["request-invalid"]),
    "shallow-or-grafted": lambda w: t_grafted(w),
    "unsupported-object-format": lambda w: (
        git_answers(w, "--show-object-format=storage", S),
        (w.run("verify", w.oids[-1]), ["unsupported-object-format"]),
    )[1],
    "git-failed": lambda w: (
        fault(w.home, "* rev-parse --path-format=absolute --git-common-dir *", 128),
        (w.run("verify", w.oids[-1]), ["git-failed"]),
    )[1],
    "git-timeout": lambda w: (
        git_answers(w, "--git-common-dir", "", sleep=True),
        (w.run("verify", w.oids[-1], FIXTURE_DEADLINE="1"), ["git-timeout"]),
    )[1],
    "trust-not-enrolled": t_trust(
        lambda w: w.clone.git("config", "--unset", "healthos.snapshotTrustDir"),
        "trust-not-enrolled",
    ),
    "trust-setting-unreadable": t_trust(
        lambda w: fault(w.home, "* --get healthos.snapshotTrustDir *", 3),
        "trust-setting-unreadable",
    ),
    "trust-path-relative": t_trust(
        lambda w: w.clone.git("config", "healthos.snapshotTrustDir", f"{S}/trust"),
        "trust-path-relative",
    ),
    "trust-unprotected": t_trust(lambda w: w.trust.chmod(0o777), "trust-unprotected"),
    "trust-unreadable": t_trust(signers_folder, "trust-unreadable"),
    "trust-invalid": t_trust(
        lambda w: (w.trust / "policies").write_text(f"# {S}\n"), "trust-invalid"
    ),
    "store-unusable": t_import(
        lambda w: (open_store(w), [str(w.record(w.oids[-1]))])[1], "store-unusable"
    ),
    "record-unconfirmed": t_import(lambda w: [str(unreadable_copy(w))], "record-unconfirmed"),
    "record-conflict": t_import(
        lambda w: (w.store(w.oids[-1]), [str(w.record(w.oids[-1], scanner="8.30.2"))])[1],
        "record-conflict",
    ),
    "record-invalid": t_import(lambda w: [str(garbage(w))], "record-invalid"),
    "record-duplicate": t_import(
        lambda w: [str(w.record(w.oids[-1])), str(w.record(w.oids[-1], scanner="8.30.2"))],
        "record-duplicate",
    ),
    "transfer-ids-invalid": t_import(
        lambda w: ["--tip", S, str(w.record(w.oids[-1]))], "transfer-ids-invalid"
    ),
    "transfer-not-descendant": t_import(
        lambda w: ["--base", unrelated(w), "--tip", w.oids[-1], str(w.record(w.oids[-1]))],
        "transfer-not-descendant",
    ),
    "transfer-empty": t_import(
        lambda w: ["--base", w.oids[-1], "--tip", w.oids[-1], str(w.record(w.oids[-1]))],
        "transfer-empty",
    ),
    "transfer-extra-record": t_import(
        lambda w: [
            "--base",
            w.oids[0],
            "--tip",
            w.oids[-1],
            str(w.record(w.oids[1])),
            str(w.record(w.oids[-1])),
            str(w.record(w.oids[0])),
        ],
        "transfer-extra-record",
    ),
    "transfer-incomplete": t_import(
        lambda w: ["--base", w.oids[0], "--tip", w.oids[-1], str(w.record(w.oids[-1]))],
        "transfer-incomplete",
    ),
    "io-error": lambda w: (
        w.run(
            "issue",
            "--tree",
            w.oids[-1],
            "--message-file",
            str(w.tmp / f"{S}-absent"),
            "--outcomes",
            str(w.tmp / f"{S}-absent"),
        ),
        ["io-error"],
    ),
    "issue-audit-record": t_issue(broken_audit_record, "issue-audit-record"),
    "issue-setting-missing": t_issue(
        lambda w: (
            w.clone.git("config", "--unset", "healthos.snapshotSigningKey"),
            audit_record(w),
        )[1],
        "issue-setting-missing",
    ),
    "issue-policy-invalid": t_issue(
        lambda w: (w.clone.git("config", "healthos.snapshotPolicy", f"{S} Bad"), audit_record(w))[
            1
        ],
        "issue-policy-invalid",
    ),
    "issue-message-differs": t_issue(lambda w: message_differs(w), "issue-message-differs"),
    "issue-key-invalid": t_issue(
        lambda w: (
            w.clone.git("config", "healthos.snapshotSigningKey", str(garbage(w))),
            audit_record(w),
        )[1],
        "issue-key-invalid",
    ),
    "issue-scanner-version": t_issue(t_scanner_version, "issue-scanner-version"),
    "issue-commit-failed": t_issue(lambda w: commit_fails(w), "issue-commit-failed"),
    "issue-commit-differs": t_issue(t_commit_differs, "issue-commit-differs"),
    "issue-signing-failed": lambda w: (
        w.run(
            *audit_record(w),
            FIXTURE_SSH_KEYGEN=str(
                program(
                    w,
                    "no-sign",
                    f'[ "$1 $2" = "-Y sign" ] && exit 1\nexec {receipts.SSH_KEYGEN} "$@"',
                )
            ),
        ),
        ["issue-signing-failed"],
    ),
    "interrupted": lambda w: (t_interrupted(w), ["interrupted"]),
    "unexpected-failure": t_issue(lambda w: not_utf8_outcomes(w), "unexpected-failure"),
}
# Positions and counts each driven refusal must print, in the order of its lines.
RECEIPT_NUMBERS: dict[str, list[int | None]] = {
    "pushed-unreadable": [1],
    "record-invalid": [1],
    "record-duplicate": [2],
    "transfer-extra-record": [3],  # the third record names the base
    "transfer-incomplete": [1],  # the middle commit has no receipt
}


def t_interrupted(w: Tool) -> subprocess.CompletedProcess[str]:
    """SIGINT while check-push waits on its standard input."""
    ready = w.tmp / "ready"
    process = subprocess.Popen(
        ["python3", "-I", str(w.clone.path / "scripts/github_snapshot_receipt.py"), "check-push"],
        cwd=w.clone.path,
        env={**w.clone.env, "FIXTURE_READY": str(ready)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for _ in range(300):
        if ready.exists():
            break
        time.sleep(0.1)
    process.send_signal(signal.SIGINT)
    stdout, stderr = process.communicate(timeout=60)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def store_files(w: Tool) -> dict[str, tuple[int, int, int]]:
    store = w.store_dir
    if store is None or not store.is_dir() or not os.access(store, os.R_OK | os.X_OK):
        return {}
    return {
        path.name: (info.st_ino, info.st_size, info.st_mtime_ns)
        for path in store.iterdir()
        for info in [path.lstat()]
    }


def git_answers(w: Tool, argument: str, answer: str, sleep: bool = False) -> None:
    action = "exec sleep 30" if sleep else f"{{ echo '{answer}'; exit 0; }}"
    (w.home / "bin/git").write_text(
        f"#!/bin/sh\n{GIT_SENTINEL}\n"
        f'for a do [ "$a" = "{argument}" ] && {action}; done\nexec "{REAL_GIT}" "$@"\n'
    )


def open_store(w: Tool) -> None:
    store = store_path(w.clone, w.oids[-1]).parent
    store.mkdir(parents=True)
    store.chmod(0o755)


# The refusals raised after `import` or `issue` recorded the store (watch_store) in these drivers.
RECEIPT_STATEFUL = {
    "commits-unreadable",
    "record-conflict",
    "record-duplicate",
    "record-invalid",
    "record-unconfirmed",
    "store-unusable",
    "transfer-empty",
    "transfer-extra-record",
    "transfer-ids-invalid",
    "transfer-incomplete",
    "transfer-not-descendant",
    "issue-commit-differs",
    "issue-commit-failed",
    "issue-key-invalid",
    "issue-message-differs",
    "issue-policy-invalid",
    "issue-scanner-version",
    "issue-setting-missing",
    "issue-signing-failed",
}


def unreadable_copy(w: Tool) -> Path:
    """The record of a commit stored, then made unreadable; a byte-identical copy to import."""
    stored = w.store(w.oids[-1])
    copy = w.tmp / f"{S}-copy.json"
    copy.write_bytes(stored.read_bytes())
    stored.chmod(0)
    return copy


def garbage(w: Tool) -> Path:
    path = w.tmp / f"{S}-garbage.json"
    path.write_text(f"{S}\n")
    return path


def unrelated(w: Tool) -> str:
    return w.clone.git("commit-tree", "HEAD^{tree}", "-m", f"{S} unrelated")


def message_differs(w: Tool) -> list[str]:
    args = audit_record(w)
    Path(args[args.index("--message-file") + 1]).write_bytes(f"{S} other\n".encode())
    return args


def commit_fails(w: Tool) -> list[str]:
    args = audit_record(w)
    fault(w.home, "* commit-tree *", 128)
    return args


def not_utf8_outcomes(w: Tool) -> list[str]:
    args = audit_record(w)
    Path(args[-1]).write_bytes(b"\xff\xfe" + S.encode())
    return args


@pytest.mark.parametrize("code", sorted(receipt_table()))
def test_every_receipt_tool_refusal_prints_listed_lines_and_nothing_private(
    tw: Tool, code: str
) -> None:
    assert code in RECEIPT_DRIVERS, f"no driver for the receipt tool refusal {code}"
    skip_unreadable_as_root("receipt", code)
    result, codes = RECEIPT_DRIVERS[code](tw)
    before = tw.store_before if tw.store_before is not None else {}
    expected = codes or [code]
    status = 2 if "issue" in result.args else 1  # the builder's own step exits 2
    if expected[-1] == "receipts-invalid":  # one line per commit (position 1), then the count
        first = 1 if "{n}" in receipt_table()[expected[0]] else None
        numbers: list[int | None] = [first, 1]
    else:
        numbers = RECEIPT_NUMBERS.get(code, [None])
    assert refused(result, "github_snapshot_receipt", *expected, status=status, numbers=numbers)
    no_sentinel(result)
    states = printed_states("github_snapshot_receipt", result.stderr)
    # Every refusal after `import` or `issue` began storing must say what the store is; none other.
    assert len(states) == (1 if code in RECEIPT_STATEFUL else 0), states
    if states == ["store-unchanged"]:
        assert tw.store_before is not None and store_files(tw) == before
    if states == ["store-changed"]:
        assert store_files(tw) != before


# --- 2d. the transfer script ----------------------------------------------------------------------


@dataclass
class Transfer:
    builder: Repo
    publisher: Repo
    directory: Path
    published: str
    new: list[str]
    tmp: Path

    def run(self, repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", "-I", str(repo.path / "scripts/github_snapshot_transfer.py"), *args],
            cwd=repo.path,
            env=repo.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def stage(self, published: str | None = None) -> subprocess.CompletedProcess[str]:
        return self.run(
            self.builder,
            "stage",
            "--published",
            published or self.published,
            "--dir",
            str(self.directory),
        )

    def receive(self, published: str | None = None) -> subprocess.CompletedProcess[str]:
        return self.run(
            self.publisher,
            "receive",
            "--published",
            published or self.published,
            "--dir",
            str(self.directory),
        )

    def staged(self) -> None:
        assert self.stage().returncode == 0


@pytest.fixture
def xw(branch_repo: Repo, tmp_path: Path) -> Transfer:
    from test_snapshot_guard_findings import handoff

    builder, publisher, directory, published, new = handoff(branch_repo, tmp_path)
    for clone in (builder, publisher):
        sentinel_git(Path(clone.env["HOME"]))
    # One more snapshot, built under the sentinel Git, whose transferred content holds S.
    from test_snapshot_guard_findings import snapshot

    new = [*new, snapshot(builder, f"{S} four\n")]
    return Transfer(builder, publisher, directory, published, new, tmp_path)


def x_after_stage(
    change: Callable[[Transfer], object],
) -> Callable[[Transfer], subprocess.CompletedProcess[str]]:
    def drive(w: Transfer) -> subprocess.CompletedProcess[str]:
        w.staged()
        change(w)
        return w.receive()

    return drive


def x_publisher_git(body: str) -> Callable[[Transfer], None]:
    def change(w: Transfer) -> None:
        state = w.tmp / "update-done"
        (Path(w.publisher.env["HOME"]) / "bin/git").write_text(
            f'#!/bin/sh\n{GIT_SENTINEL}\nREAL="{REAL_GIT}"\nSTATE="{state}"\n'
            f'{body}\nexec "$REAL" "$@"\n'
        )

    return change


def x_two_heads(w: Transfer) -> None:
    for path in w.directory.iterdir():
        path.unlink()
    w.builder.git("branch", f"{S}-extra", "github-main")
    w.builder.git(
        "bundle",
        "create",
        str(w.directory / "snapshot.bundle"),
        f"{w.published}..github-main",
        f"refs/heads/{S}-extra",
    )
    (w.directory / "receipt-0001.json").write_bytes(store_path(w.builder, w.new[-1]).read_bytes())


def x_stage_mode(w: Transfer) -> subprocess.CompletedProcess[str]:
    script = w.builder.path / "scripts/github_snapshot_transfer.py"
    script.write_text(script.read_text().replace("info.st_gid != folder.st_gid", "True"))
    return w.stage()


def x_unreadable_dir(w: Transfer) -> subprocess.CompletedProcess[str]:
    w.directory.chmod(0o300)
    try:
        return w.stage()
    finally:
        w.directory.chmod(0o750)


TRANSFER_DRIVERS: dict[str, Callable[[Transfer], subprocess.CompletedProcess[str]]] = {
    "usage": lambda w: w.run(w.builder, "stage", f"--{S}"),
    "directory-unusable": lambda w: (w.directory.chmod(0o777), w.stage())[1],
    "directory-not-empty": lambda w: ((w.directory / f"{S}.txt").write_text(S), w.stage())[1],
    "published-id-invalid": lambda w: w.stage(S),
    "published-id-unknown": lambda w: w.stage("1" * 40),
    "branch-unreadable": lambda w: (
        fault(
            Path(w.builder.env["HOME"]),
            "* show-ref --exists refs/heads/github-main *",
            128,
        ),
        w.stage(),
    )[1],
    "builder-branch-missing": lambda w: (
        w.builder.git("branch", "-m", "github-main", f"{S}-renamed"),
        w.stage(),
    )[1],
    "nothing-new": lambda w: w.stage(w.new[-1]),
    "not-descendant": lambda w: w.stage(
        w.builder.git("commit-tree", "main^{tree}", "-m", f"{S} side")
    ),
    "ledger-receipt-missing": lambda w: (store_path(w.builder, w.new[-1]).unlink(), w.stage())[1],
    "ledger-receipt-unreadable": lambda w: (store_path(w.builder, w.new[-1]).chmod(0), w.stage())[
        1
    ],
    "branch-in-use": x_after_stage(lambda w: held_by_bisect(w.publisher, w.tmp / f"{S}-held")),
    "worktree-state-unreadable": x_after_stage(
        lambda w: unreadable_rebase_state(w.publisher, w.tmp / f"{S}-held")
    ),
    "branch-symbolic": x_after_stage(
        lambda w: (
            w.publisher.git("update-ref", "-d", "refs/heads/github-main"),
            w.publisher.git("symbolic-ref", "refs/heads/github-main", f"refs/heads/{S}-other"),
        )
    ),
    "staged-mode": x_stage_mode,
    "initial-branch-exists": lambda w: (
        w.staged(),
        w.run(w.publisher, "receive", "--initial", "--dir", str(w.directory)),
    )[1],
    "published-mismatch": lambda w: (
        w.staged(),
        w.receive(w.publisher.git("rev-parse", "github-main~1")),
    )[1],
    "branch-checked-out": x_after_stage(
        lambda w: (
            w.publisher.git("worktree", "add", "-q", str(w.tmp / f"{S}-wt"), "github-main") and None
        )
    ),
    "staged-unreadable": x_after_stage(
        lambda w: sorted(w.directory.glob("receipt-*.json"))[0].chmod(0)
    ),
    "no-receipts": x_after_stage(
        lambda w: [path.unlink() for path in w.directory.glob("receipt-*.json")] and None
    ),
    "bundle-invalid": x_after_stage(
        lambda w: (w.directory / "snapshot.bundle").write_text(f"{S}\n")
    ),
    "bundle-heads": x_after_stage(x_two_heads),
    "unbundle-failed": x_after_stage(
        lambda w: (w.directory / "snapshot.bundle").write_bytes(
            (w.directory / "snapshot.bundle").read_bytes()[:-200]
        )
    ),
    "import-refused": x_after_stage(
        lambda w: sorted(w.directory.glob("receipt-*.json"))[-1].unlink()
    ),
    "import-incomplete": x_after_stage(
        lambda w: (w.publisher.path / "scripts/github_snapshot_receipt.py").write_text(
            f"print('{S}')\n"
        )
    ),
    "update-unconfirmed": x_after_stage(x_publisher_git('[ "$1" = update-ref ] && exit 1')),
    "interrupted": lambda w: x_interrupted(w),
    "git-failed": lambda w: (
        fault(Path(w.publisher.env["HOME"]), "* worktree list *", 128),
        w.staged(),
        w.receive(),
    )[2],
    "unexpected-failure": x_unreadable_dir,
}


def x_interrupted(w: Transfer) -> subprocess.CompletedProcess[str]:
    """SIGTERM to the whole receive while `git bundle verify` runs."""
    w.staged()
    ready = w.tmp / "ready"
    x_publisher_git(f'[ "$1 $2" = "bundle verify" ] && {{ touch "{ready}"; exec sleep 30; }}')(w)
    process = subprocess.Popen(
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
    for _ in range(300):
        if ready.exists():
            break
        time.sleep(0.1)
    os.killpg(process.pid, signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=60)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


TRANSFER_NUMBERS = {
    "ledger-receipt-missing": 1,  # the newest commit is staged first
    "ledger-receipt-unreadable": 1,
    "staged-unreadable": 2,  # the bundle is file 1, the first receipt file 2
}
# Refusals before the start state is known claim no state; every later one reports it.
TRANSFER_STATELESS = {"usage", "directory-unusable", "directory-not-empty", "unexpected-failure"}


def check_transfer_states(w: Transfer, states: list[str]) -> None:
    """Each printed state is what the exact github-main ref or the transfer directory is now."""
    now = exact_ref(w.publisher.path, "github-main")
    for state in states:
        if state == "branch-at-start":
            assert now == w.published
        elif state == "branch-absent":
            assert now == "absent"
        elif state == "branch-symbolic":
            assert now == "symbolic"
        elif state == "branch-at-tip":
            assert now == w.new[-1]
        elif state == "branch-elsewhere":
            assert now not in (w.published, w.new[-1])
        elif state == "directory-empty":
            assert not any(w.directory.iterdir())
        elif state == "directory-not-empty":
            assert any(w.directory.iterdir())
        else:
            assert state in ("branch-unknown", "directory-unknown"), state


@pytest.mark.parametrize("code", sorted(transfer_table()))
def test_every_transfer_refusal_prints_one_listed_line_and_nothing_private(
    xw: Transfer, code: str
) -> None:
    assert code in TRANSFER_DRIVERS, f"no driver for the transfer refusal {code}"
    skip_unreadable_as_root("transfer", code)
    result = TRANSFER_DRIVERS[code](xw)
    assert refused(
        result, "github_snapshot_transfer", code, status=1, numbers=[TRANSFER_NUMBERS.get(code)]
    )
    no_sentinel(result)
    states = printed_states("github_snapshot_transfer", result.stderr)
    assert len(states) == (0 if code in TRANSFER_STATELESS else 1), states
    check_transfer_states(xw, states)


@pytest.mark.parametrize(
    "body,state",
    [
        ('[ "$1" = update-ref ] && exit 1', "branch-at-start"),
        (
            '[ "$1" = update-ref ] && { "$REAL" update-ref refs/heads/github-main '
            '"$("$REAL" rev-parse github-main~1)"; exit 1; }',
            "branch-elsewhere",
        ),
        ('[ "$1" = update-ref ] && { "$REAL" "$@"; exit 1; }', "branch-at-tip"),
        (
            '[ "$1" = update-ref ] && { touch "$STATE"; exit 1; }\n'
            '[ -e "$STATE" ] && [ "$1" = show-ref ] && exit 1',
            "branch-unknown",
        ),
        # Success reported, yet the branch read back is not the tip: still not a success.
        (
            '[ "$1" = update-ref ] && { "$REAL" update-ref refs/heads/github-main '
            '"$("$REAL" rev-parse github-main~1)"; exit 0; }',
            "branch-elsewhere",
        ),
    ],
)
def test_a_failed_update_reports_what_github_main_is_read_back_at(
    xw: Transfer, body: str, state: str
) -> None:
    xw.staged()
    x_publisher_git(body)(xw)
    result = xw.receive()
    assert refused(result, "github_snapshot_transfer", "update-unconfirmed", status=1)
    assert printed_states("github_snapshot_transfer", result.stderr) == [state]
    if state != "branch-unknown":
        check_transfer_states(xw, [state])


def test_a_report_failure_after_the_move_is_not_called_unchanged(xw: Transfer) -> None:
    """The move succeeded; a stdout nobody reads makes reporting fail: exit 3, no refusal."""
    xw.staged()
    process = subprocess.Popen(
        [
            "python3",
            "-I",
            str(xw.publisher.path / "scripts/github_snapshot_transfer.py"),
            "receive",
            "--published",
            xw.published,
            "--dir",
            str(xw.directory),
        ],
        cwd=xw.publisher.path,
        env=xw.publisher.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout and process.stderr
    process.stdout.close()  # the report has nowhere to go
    errors = process.stderr.read()
    assert process.wait(timeout=120) == 3, errors
    assert "unchanged" not in errors and "refused" not in errors
    assert exact_ref(xw.publisher.path, "github-main") == xw.new[-1]


# --- 3. the cases the third review reported, as it ran them ---------------------------------------
# Independent of the tables, so they also run against the revision the review read.


def test_reported_override_refusal_repeats_no_argument_or_path(bw: Builder) -> None:
    (bw.home / "bin/git").unlink()  # the plain Git: only the argument carries the sentinel
    result = bw.run("--dry-run", "--override", f"{S}-absent.txt=main", override=False)
    assert result.returncode == 2 and result.stdout == ""
    no_sentinel(result)


def test_reported_git_error_text_does_not_pass_through_the_builder(bw: Builder) -> None:
    fault(bw.home, "* ls-files *", 128)
    result = bw.run(override=False)
    assert result.returncode == 2 and result.stdout == ""
    no_sentinel(result)


def test_reported_scanner_output_does_not_pass_through_the_hook(hw: Hook) -> None:
    result = h_scanner("reject")(hw)
    assert result.returncode == 1
    no_sentinel(result)


def test_reported_import_output_is_not_shown_before_the_move(xw: Transfer) -> None:
    xw.staged()
    (xw.publisher.path / "scripts/github_snapshot_receipt.py").write_text(f"print('{S}')\n")
    result = xw.receive()
    assert result.returncode == 1
    no_sentinel(result)
    assert exact_ref(xw.publisher.path, "github-main") == xw.published


def test_reported_concurrent_move_is_not_called_unchanged(xw: Transfer) -> None:
    xw.staged()
    x_publisher_git(
        '[ "$1" = update-ref ] && { "$REAL" update-ref refs/heads/github-main '
        '"$("$REAL" rev-parse github-main~1)"; exit 1; }'
    )(xw)
    result = xw.receive()
    assert result.returncode == 1
    now = exact_ref(xw.publisher.path, "github-main")
    assert now not in (xw.published, xw.new[-1])  # the other writer's move is kept
    assert "unchanged" not in result.stderr  # and the message does not deny it


def test_a_bounded_read_past_its_limit_is_always_too_large(tmp_path: Path) -> None:
    """macOS refuses killpg with EPERM once the group has only exited members.

    The hook's bounded reader ends the writer's group in `finally`; an uncaught EPERM there
    replaced the intended status 125 with a crash, so about one run in six named the wrong
    refusal. Every run must report the overflow.
    """
    hook = (ROOT / "scripts/hooks/pre-push").read_text(encoding="utf-8")
    opening = 'output="$("$PYTHON" -I -S -c \''
    start = hook.index(opening) + len(opening)
    reader = tmp_path / "reader.py"
    reader.write_text(hook[start : hook.index('\n\' "$@"', start)], encoding="utf-8")
    writer = tmp_path / "writer"
    writer.write_text(f"#!/bin/sh\nprintf '%s' '{'x' * 70000}'\nexit 0\n", encoding="utf-8")
    writer.chmod(0o700)
    statuses = [
        subprocess.run(
            [
                "/usr/bin/python3",
                "-I",
                "-S",
                str(reader),
                "10",
                "65536",
                "/bin/sh",
                "-c",
                f'{writer} "$@"',
                str(writer),
            ],
            capture_output=True,
            check=False,
        ).returncode
        for _ in range(40)
    ]
    assert statuses == [125] * 40
