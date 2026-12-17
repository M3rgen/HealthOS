"""scripts/hooks/pre-push decides by explicit approval only; every break of a part refuses.

The hook exits 0 only when its entry point receives one approval line from the supervisor, and
the supervisor relays it only when the checked run exited 0 and the receipt verifier (or one of
the listed exemptions) wrote that line for the digest of exactly this ref list. These tests break
each embedded program and each helper in turn and require a refusal: a break that lets the hook
exit 0 fails here. Disposable repositories, fixture keys, no network.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from support.snapshot_receipts import record_snapshot
from test_branch_scripts import ROOT, Repo
from test_github_publication import PRIVATE_URL, ZERO, push, record_gate
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo

HOOK = ROOT / "scripts/hooks/pre-push"

# --- the scenarios that succeed when nothing is broken -------------------------------------------


def github_snapshot(repo: Repo) -> str:
    """A snapshot commit on the advertised base with both receipts: the hook approves it."""
    base = repo.git("rev-parse", "main")
    oid = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    return f"refs/heads/github-main {oid} refs/heads/main {base}\n"


def run_github(repo: Repo) -> subprocess.CompletedProcess[str]:
    return push(repo, github_snapshot(repo), timeout=120)


def run_github_with_git_ssh(repo: Repo) -> subprocess.CompletedProcess[str]:
    # GIT_SSH makes the hook quote that program with its embedded Python for the listing.
    repo.env["GIT_SSH"] = "/usr/bin/ssh"
    return push(repo, github_snapshot(repo), timeout=120)


def private_update(repo: Repo) -> str:
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    return f"refs/heads/eklenti/x {repo.git('rev-parse', 'eklenti/x')} refs/heads/x {ZERO}\n"


def run_private(repo: Repo) -> subprocess.CompletedProcess[str]:
    return push(repo, private_update(repo), "mirror", PRIVATE_URL, timeout=120)


def run_deletion(repo: Repo) -> subprocess.CompletedProcess[str]:
    base = repo.git("rev-parse", "main")
    return push(repo, f"(delete) {ZERO} refs/heads/snapshot/v8.0.0 {base}\n", timeout=120)


def run_nothing(repo: Repo) -> subprocess.CompletedProcess[str]:
    return push(repo, "", timeout=120)


def run_ancestry_refusal(repo: Repo) -> subprocess.CompletedProcess[str]:
    """Refused before any receipt: a private commit (the witness writer runs only here)."""
    oid = repo.git("rev-parse", "eklenti/x")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    return push(repo, f"refs/heads/github-main {oid} refs/heads/main {ZERO}\n", timeout=120)


SCENARIOS: dict[str, Callable[[Repo], subprocess.CompletedProcess[str]]] = {
    "github": run_github,
    "github-git-ssh": run_github_with_git_ssh,
    "private": run_private,
    "deletion": run_deletion,
    "nothing": run_nothing,
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_each_scenario_is_approved_when_nothing_is_broken(repo: Repo, scenario: str) -> None:
    """The control for every mutation below: the unbroken hook exits 0 here."""
    result = SCENARIOS[scenario](repo)
    assert result.returncode == 0, result.stderr


def test_the_ancestry_scenario_is_refused_when_nothing_is_broken(repo: Repo) -> None:
    result = run_ancestry_refusal(repo)
    assert result.returncode == 1 and "new private commit" in result.stderr


# --- breaking each embedded program --------------------------------------------------------------

# Bodies without apostrophes, so the shell quoting of the mutated hook stays intact.
PROGRAM_BREAKS = {
    "syntax-error": "(",
    "exit-1": "import sys; sys.exit(1)",
    "exit-0-without-approval": "import sys; sys.exit(0)",
    "killed": "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
    "missing": "",
}
# Each embedded program: where its single-quoted text starts and ends in the hook, and the
# scenarios in which it runs.
PROGRAMS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "supervisor": ("HOOK_SUPERVISOR='", "\n'\n", ("github", "private", "deletion", "nothing")),
    "ref-reader": (
        'ref_stream="$("$PYTHON" -I -S -c \'',
        "\n' 2>/dev/null)",
        ("github", "private", "nothing"),
    ),
    "bounded-output": ('output="$("$PYTHON" -I -S -c \'', '\n\' "$@"', ("github",)),
    "ssh-command-quote": ("'import shlex, sys;", "'", ("github-git-ssh",)),
    # Runs only on a refusal path; breaking it must not turn that refusal into an approval.
    "witness": ('common" "$$"', "", ("ancestry",)),
}


def break_program(text: str, name: str, body: str) -> str:
    start, end, _ = PROGRAMS[name]
    if name == "witness":
        # The witness program is the single-quoted text that ends just before `"$common" "$$"`.
        close = text.index('\n\' "$common" "$$"')
        open_ = text.rindex("-c '\n", 0, close) + len("-c '")
        return text[:open_] + "\n" + body + text[close:]
    if name == "ssh-command-quote":
        first = text.index(start) + 1
        last = text.index("'", first)
        return text[:first] + body + text[last:]
    first = text.index(start) + len(start)
    last = text.index(end, first)
    return text[:first] + "\n" + body + text[last:]


def program_cases() -> list[tuple[str, str, str]]:
    return [
        (name, kind, scenario)
        for name, (_, _, scenarios) in PROGRAMS.items()
        for kind in PROGRAM_BREAKS
        for scenario in scenarios
    ]


def run_scenario(repo: Repo, scenario: str) -> subprocess.CompletedProcess[str]:
    return run_ancestry_refusal(repo) if scenario == "ancestry" else SCENARIOS[scenario](repo)


@pytest.mark.parametrize("name,kind,scenario", program_cases())
def test_a_broken_embedded_program_refuses(repo: Repo, name: str, kind: str, scenario: str) -> None:
    hook = repo.path / "scripts/hooks/pre-push"
    original = hook.read_text()
    broken = break_program(original, name, PROGRAM_BREAKS[kind])
    assert broken != original
    hook.write_text(broken)
    result = run_scenario(repo, scenario)
    assert result.returncode != 0, f"{name} {kind} in {scenario} approved: {result.stderr}"


@pytest.mark.parametrize("kind", ["syntax-error", "exit-1", "killed"])
def test_a_broken_interpreter_probe_refuses(repo: Repo, kind: str) -> None:
    """`python -c ''` only proves the interpreter runs; its exit 0 is the unbroken program."""
    hook = repo.path / "scripts/hooks/pre-push"
    text = hook.read_text()
    assert text.count("-I -S -c '' ") == 2
    hook.write_text(text.replace("-I -S -c '' ", f"-I -S -c '{PROGRAM_BREAKS[kind]}' "))
    assert run_github(repo).returncode != 0


# --- breaking each helper the hook runs ----------------------------------------------------------

SCRIPT_BREAKS = {
    "syntax-error": "#!/bin/sh\nif then fi (\n",
    "exit-1": "#!/bin/sh\nexit 1\n",
    "exit-0-without-output": "#!/bin/sh\nexit 0\n",
    "killed": "#!/bin/sh\nkill -9 $$\n",
}


def fake(path: Path, kind: str) -> None:
    if kind == "missing":
        path.unlink(missing_ok=True)
        return
    path.write_text(SCRIPT_BREAKS[kind])
    path.chmod(0o755)


@pytest.mark.parametrize("kind", [*SCRIPT_BREAKS, "missing", "not-executable"])
@pytest.mark.parametrize("scenario", ["github", "private"])
def test_a_broken_interpreter_refuses(repo: Repo, kind: str, scenario: str) -> None:
    program = Path(repo.env["HOME"]) / "broken-python3"
    if kind == "not-executable":
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o644)
    else:
        fake(program, kind)
    hook = repo.path / "scripts/hooks/pre-push"
    text = hook.read_text()
    assert text.count("PYTHON=/usr/bin/python3\n") == 1
    hook.write_text(text.replace("PYTHON=/usr/bin/python3\n", f"PYTHON={program}\n"))
    assert run_scenario(repo, scenario).returncode != 0


VERIFIER_BREAKS = {
    "syntax-error": "(\n",
    "exit-1": "raise SystemExit(1)\n",
    "exit-0-without-approval": "raise SystemExit(0)\n",
    "killed": "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n",
}


@pytest.mark.parametrize("kind", [*VERIFIER_BREAKS, "missing"])
def test_a_broken_receipt_verifier_refuses(repo: Repo, kind: str) -> None:
    verifier = repo.path / "scripts/github_snapshot_receipt.py"
    update = github_snapshot(repo)
    if kind == "missing":
        verifier.unlink()
    else:
        verifier.write_text(VERIFIER_BREAKS[kind])
    result = push(repo, update, timeout=120)
    assert result.returncode != 0, result.stderr


@pytest.mark.parametrize("kind", [*SCRIPT_BREAKS, "missing"])
def test_a_broken_signature_program_refuses(repo: Repo, kind: str) -> None:
    """An exit status of ssh-keygen alone never verifies: its exact Good line is required."""
    program = Path(repo.env["HOME"]) / "fixture-ssh-keygen"
    fake(program, kind)
    repo.env["FIXTURE_SSH_KEYGEN"] = str(program)
    assert run_github(repo).returncode != 0


@pytest.mark.parametrize("kind", [*SCRIPT_BREAKS, "missing"])
@pytest.mark.parametrize("scenario", ["github", "private"])
def test_a_broken_git_refuses(repo: Repo, kind: str, scenario: str) -> None:
    update = github_snapshot(repo) if scenario == "github" else private_update(repo)
    hook = repo.path / "scripts/hooks/pre-push"
    if kind == "missing":
        # No git anywhere on the hook's fixed PATH.
        empty = Path(repo.env["HOME"]) / "empty"
        empty.mkdir()
        text = hook.read_text()
        hook.write_text(re.sub(r"^HOOK_PATH=.*$", f"HOOK_PATH={empty}", text, flags=re.M))
    else:
        fake(Path(repo.env["HOME"]) / "bin/git", kind)
    if scenario == "github":
        result = push(repo, update, timeout=120)
    else:
        result = push(repo, update, "mirror", PRIVATE_URL, timeout=120)
    assert result.returncode != 0, result.stderr


@pytest.mark.parametrize("kind", ["syntax-error", "exit-1", "killed", "missing"])
def test_a_broken_scanner_refuses(repo: Repo, kind: str) -> None:
    """A scanner's exit 0 is its verdict "no finding", not an approval; the receipt still is."""
    if kind == "missing" and any(
        os.access(Path(folder, "gitleaks"), os.X_OK) for folder in ("/usr/bin", "/bin", "/usr/sbin")
    ):
        pytest.skip("a gitleaks on the fixture PATH would stand in for the missing one")
    fake(Path(repo.env["HOME"]) / "bin/gitleaks", kind)
    assert run_github(repo).returncode != 0


# --- the approval itself -------------------------------------------------------------------------


def test_only_the_verifier_writes_the_approval_line() -> None:
    text = HOOK.read_text(encoding="utf-8")
    supervisor = text.split("HOOK_SUPERVISOR='", 1)[1].split("\n'\n", 1)[0]
    outside = [
        line for line in text.replace(supervisor, "").splitlines() if not line.startswith("#")
    ]
    assert not [line for line in outside if "healthos-pre-push-approved" in line]
    verifier = (ROOT / "scripts/github_snapshot_receipt.py").read_text(encoding="utf-8")
    assert verifier.count('APPROVED = "healthos-pre-push-approved"') == 1


def test_the_exemptions_are_listed_once_and_used_by_name() -> None:
    text = HOOK.read_text(encoding="utf-8")
    assert text.count("HOOK_EXEMPT=(") == 1
    listed = set(re.search(r"^HOOK_EXEMPT=\((.*)\)$", text, re.M)[1].split())  # type: ignore[index]
    used = set(re.findall(r"hook_exempt ([a-z-]+)$", text, re.M))
    assert used == listed == {"private-target", "no-updates", "candidate-deletion"}
    # No other way out with status 0: every `exit 0` belongs to the two approval functions.
    code = [line.split("#", 1)[0] for line in text.splitlines()]
    assert sum("exit 0" in line for line in code) == 3  # hook_accept, hook_exempt, hook_approved
    assert text.index("trap 'exit 1' EXIT") < text.index("PYTHON=")


def mutate(repo: Repo, old: str, new: str) -> None:
    hook = repo.path / "scripts/hooks/pre-push"
    text = hook.read_text()
    assert text.count(old) == 1, old
    hook.write_text(text.replace(old, new))


def test_an_exemption_that_does_not_hold_is_refused_by_the_supervisor(repo: Repo) -> None:
    """A checked run that claims "no updates" for a list with updates gets no approval."""
    update = github_snapshot(repo)
    mutate(repo, 'shallow="$(git rev-parse', 'hook_exempt no-updates\nshallow="$(git rev-parse')
    result = push(repo, update, timeout=120)
    assert result.returncode == 1
    assert "ended without an approval for this push" in result.stderr


def test_an_approval_for_another_batch_is_refused(repo: Repo) -> None:
    update = github_snapshot(repo)
    mutate(repo, '--approval-fd 4 --batch "$batch"', f"--approval-fd 4 --batch {'0' * 64}")
    result = push(repo, update, timeout=120)
    assert result.returncode == 1
    assert "ended without an approval for this push" in result.stderr


def test_falling_off_the_end_of_the_checked_run_refuses(repo: Repo) -> None:
    """An `exit 0` that skips the verifier is turned into a refusal by the trap."""
    update = github_snapshot(repo)
    mutate(repo, 'receipt_request=""\n', "exit 0\n")
    assert push(repo, update, timeout=120).returncode == 1


def test_a_quoting_slip_in_the_entry_point_refuses(repo: Repo) -> None:
    """The incident of round 2: an apostrophe that ends a single-quoted program early."""
    update = github_snapshot(repo)
    mutate(repo, "# The ref list from Git arrives", "# The ref list from Git's arrives")
    assert push(repo, update, timeout=120).returncode != 0


def test_the_dispatcher_has_no_way_to_exit_0_of_its_own() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    command = re.search(r"hook\.healthos-guard\.command \\\n\s*'(.*)'$", makefile, re.M)
    assert command
    text = command[1]
    # Its only success is the hook it execs; every other path ends in `exit 1`.
    assert "exit 0" not in text and "true" not in text.replace("test ", "")
    assert text.rstrip().endswith('exec "$d/$v/pre-push" --shared')
    assert "exit 1" in text
    assert shutil.which("sh")


# --- paired faults and well-formed partial output -----------------------------------------------

PAIRS = {
    # Two approvers broken together: still no approval line for this digest.
    "supervisor-and-verifier": (("supervisor", "exit-0-without-approval"), "verifier-exit-0"),
    "reader-and-verifier": (("ref-reader", "exit-0-without-approval"), "verifier-exit-0"),
    "quoting-and-verifier": (("ssh-command-quote", "missing"), "verifier-exit-0"),
}


@pytest.mark.parametrize("pair", sorted(PAIRS))
def test_two_broken_parts_together_still_refuse(repo: Repo, pair: str) -> None:
    (name, kind), helper = PAIRS[pair]
    scenario = "github-git-ssh" if name == "ssh-command-quote" else "github"
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_text(break_program(hook.read_text(), name, PROGRAM_BREAKS[kind]))
    assert helper == "verifier-exit-0"
    (repo.path / "scripts/github_snapshot_receipt.py").write_text("raise SystemExit(0)\n")
    assert run_scenario(repo, scenario).returncode != 0


def test_a_well_formed_but_partial_ref_list_is_refused(repo: Repo) -> None:
    """A reader that reports a complete, well-formed but empty list for a non-empty push."""
    update = github_snapshot(repo)
    body = (
        "import hashlib, sys\n"
        'sys.stdout.write("healthos-ref-list " + hashlib.sha256(b"").hexdigest() + "\\n.")'
    )
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_text(break_program(hook.read_text(), "ref-reader", body))
    result = push(repo, update, timeout=120)
    assert result.returncode == 1
    assert "no-approval" in result.stderr  # the supervisor's own digest differs


def test_a_well_formed_but_partial_listing_only_asks_for_more_receipts(repo: Repo) -> None:
    """A listing cut to nothing, with its end marker: every reachable commit then needs a receipt.

    That is stricter, not weaker. With a new remote branch (old ID zero) only the listing can
    exempt the advertised base; without its receipt the cut listing makes the push refused.
    """
    base = repo.git("rev-parse", "main")
    oid = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    store = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    (store / "healthos-snapshot-audit/v1/sha1" / f"{base}.json").unlink()
    update = f"refs/heads/github-main {oid} refs/heads/main {ZERO}\n"
    assert push(repo, update, timeout=120).returncode == 0  # the listing exempts the base
    body = 'import sys\nsys.stdout.buffer.write(b"healthos-output-complete")'
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_text(break_program(hook.read_text(), "bounded-output", body))
    assert push(repo, update, timeout=120).returncode == 1
