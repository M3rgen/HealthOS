"""Findings of an independent review (December 2026) against the GitHub publication guard.

Builder, receipt verifier and pre-push hook in disposable repositories with fixture keys and
invented values only. Each test names the finding it closes:

1. scan coverage: tree paths one file system stores as one file;
2. incomplete policy reads: a reader that prints part of a list, then fails;
3. refusal output: no matching line, private ref name or unvalidated history text on either stream;
4. transfer: an import checks the whole base..tip set before anything is stored;
5. deadlines: a stalled scanner, Git read or signature check refuses and is ended;
6. builder digest: the fixture installation's own files make the signed builder release.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import pytest
from support.exact_refs import exact_ref
from support.process_state import running
from support.refusals import printed_states, refused
from support.snapshot_receipts import (
    Builder,
    configure,
    enroll,
    envelope_for,
    install_stand_in,
    named_details,
    payload_for,
    receipt_refusal,
    record_snapshot,
    run_tool,
    stand_in_for,
    store_path,
)
from test_branch_scripts import MIGRATION, ROOT, Repo
from test_github_location_publication import LAT, LON
from test_github_publication import branch_repo as branch_repo
from test_github_publication import git_shim, push, record_gate
from test_github_publication import repo as repo

from scripts import github_snapshot_checks as checks
from scripts import github_snapshot_receipt as receipts

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("ssh-keygen") is None,
    reason="git and ssh-keygen are required",
)

SENTINEL = "zq7sentinel"  # invented; must never reach stdout or stderr of a refusal


# --- helpers -------------------------------------------------------------------------------------


def common_dir(repo: Repo) -> Path:
    return Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))


def ledger(repo: Repo) -> Path:
    return common_dir(repo) / "healthos-snapshot-audit"


def diagnostics(repo: Repo, result: subprocess.CompletedProcess[str]) -> str:
    """The owner-only diagnostic file `result`'s line names, and only that one."""
    named = re.findall(r"\[details: (healthos-[a-z-]+-diagnostics/[^\]\s]+)\]", result.stderr)
    assert len(named) == 1, result.stderr
    path = common_dir(repo) / named[0]
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    return path.read_text(encoding="utf-8", errors="replace")


def path_shim(repo: Repo, name: str, body: str) -> None:
    """`$HOME/bin/<name>` runs `body`, then the real program (the builder's PATH has it first)."""
    real = shutil.which(name)
    assert real
    path = Path(repo.env["HOME"]) / "bin" / name
    path.write_text(f'#!/bin/sh\n{body}\nexec "{real}" "$@"\n')
    path.chmod(0o755)


def scanner_ran(repo: Repo) -> bool:
    return (Path(repo.env["HOME"]) / "scanner-args").exists()


def stage(repo: Repo, files: dict[str, bytes], message: str = "fixture") -> None:
    """Commit exact paths through the index, as a case-insensitive working tree cannot hold them.

    Git on macOS rewrites decomposed names to precomposed ones by default; a tree made elsewhere
    can hold both spellings, so this index keeps names exactly as given.
    """
    repo.git("config", "core.precomposeUnicode", "false")
    for path, data in files.items():
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=repo.path,
            env=repo.env,
            input=data,
            capture_output=True,
            check=True,
        ).stdout.decode()
        repo.git("update-index", "--add", "--cacheinfo", f"100644,{blob.strip()},{path}")
    repo.git("commit", "-q", "-m", message)


def unchanged(repo: Repo, before: str) -> None:
    """No receipt was minted and the snapshot branch did not move."""
    assert exact_ref(repo.path, "github-main") == before
    store = ledger(repo) / "v1"
    assert not store.exists() or not list(store.rglob("*.json"))


def quiet(result: subprocess.CompletedProcess[str], *secrets: str) -> None:
    for secret in secrets:
        assert secret not in result.stdout, result.stdout
        assert secret not in result.stderr, result.stderr


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def merges_names(directory: Path) -> str | None:
    """How this volume treats two spellings: None if it keeps them apart, else the kind."""
    (directory / "Probe").write_bytes(b"1")
    try:
        with open(directory / "probe", "xb"):
            return None
    except FileExistsError:
        return "case"


# --- 1. scan coverage ----------------------------------------------------------------------------

COLLISIONS = {
    "case": {"docs/Guide.md": b"one\n", "docs/guide.md": f"two {SENTINEL}\n".encode()},
    "unicode-normalisation": {
        nfc("docs/caf\u00e9.md"): b"one\n",
        nfd("docs/caf\u00e9.md"): f"two {SENTINEL}\n".encode(),
    },
    "folded-letter": {"docs/stra\u00dfe.md": b"one\n", "docs/strasse.md": b"two\n"},
    "file-and-folder": {"Data": b"one\n", "data/notes.md": b"two\n"},
    "folder-spellings": {"Docs/a.md": b"one\n", "docs/b.md": b"two\n"},
}


@pytest.mark.parametrize("case", COLLISIONS)
def test_colliding_tree_paths_stop_the_build_before_any_scan(branch_repo: Repo, case: str) -> None:
    repo = branch_repo
    stage(repo, COLLISIONS[case])
    before = exact_ref(repo.path, "github-main")
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "colliding-paths", status=1)
    assert not scanner_ran(repo)
    unchanged(repo, before)
    quiet(result, SENTINEL, "Guide.md", "strasse")
    assert " and " in diagnostics(repo, result)


def test_paths_that_stay_apart_on_every_volume_still_build(branch_repo: Repo) -> None:
    stage(branch_repo, {"docs/name.md": b"one\n", "docs/name.md.txt": b"two\n"})
    assert branch_repo.run("github_snapshot.sh").returncode == 0


def test_scan_directory_refuses_paths_this_volume_merges(
    branch_repo: Repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Below the portable check: exclusive creation and the inventory, on the volume itself."""
    probe = tmp_path / "volume-probe"
    probe.mkdir()
    if merges_names(probe) is None:
        pytest.skip(
            f"the temporary volume at {tmp_path} keeps Probe and probe apart (case-sensitive); "
            "this test needs a case-insensitive volume such as the default macOS APFS volume"
        )
    stage(branch_repo, {"docs/Guide.md": b"one\n", "docs/guide.md": b"two\n"})
    tree = branch_repo.git("rev-parse", "HEAD^{tree}")
    entries = []
    for line in branch_repo.git("ls-tree", "-r", tree).splitlines():
        metadata, path = line.split("\t", 1)
        entries.append((b"blob", metadata.split()[2].encode(), path.encode()))
    ran = tmp_path / "scanner-ran"
    fake = tmp_path / "gitleaks"
    fake.write_text(f'#!/bin/sh\ntouch "{ran}"\n')
    fake.chmod(0o755)
    monkeypatch.chdir(branch_repo.path)
    monkeypatch.setattr(checks.shutil, "which", lambda name: str(fake))
    with pytest.raises(SystemExit) as stopped:
        checks.scan_tree(entries)
    assert stopped.value.code == 1
    assert not ran.exists()


def test_candidate_ignore_file_in_any_spelling_is_scanned_under_another_name(
    branch_repo: Repo,
) -> None:
    """Gitleaks reads a root .gitleaksignore; a case-insensitive volume finds .GitleaksIgnore."""
    repo = branch_repo
    stage(repo, {".GitleaksIgnore": b"invented-fingerprint:fixture.txt:generic-api-key:1\n"})
    listing = Path(repo.env["HOME"]) / "scan-root"
    (Path(repo.env["HOME"]) / "bin/gitleaks").write_text(
        '#!/bin/sh\nif [ "$*" = version ]; then echo 8.30.1; exit 0; fi\n'
        f'[ "$1" = dir ] && ls -A "$2" > "{listing}"\nexit 0\n'
    )
    assert repo.run("github_snapshot.sh", "--dry-run").returncode == 0
    names = listing.read_text().split()
    assert ".GitleaksIgnore" not in names and ".gitleaksignore" not in names
    assert any(name.startswith(".gitleaksignore.candidate") for name in names)


# --- 2. incomplete policy reads ------------------------------------------------------------------

PARTIAL = {
    # A second exclusion would be dropped: the shortened list passed the old nonempty check.
    "exclusions": (
        "healthos.githubExclude",
        ("--add", "healthos.githubExclude", "notes/second.md"),
        "notes/maintainer-log.md",
    ),
    "extensions": (
        "healthos.githubExtension",
        ("--add", "healthos.githubExtension", "eklenti/x"),
        "eklenti/apple",
    ),
}


@pytest.mark.parametrize("case", PARTIAL)
def test_a_policy_read_that_fails_after_partial_output_is_refused(
    branch_repo: Repo, case: str
) -> None:
    repo = branch_repo
    key, extra, first = PARTIAL[case]
    repo.git("config", *extra)
    repo.commit("fixture", {"notes/second.md": f"{SENTINEL}\n"})
    before = exact_ref(repo.path, "github-main")
    path_shim(
        repo,
        "git",
        f'if [ "$1" = config ]; then case " $* " in *" {key} "*)'
        f" printf '%s\\n' '{first}'; exit 3 ;; esac; fi",
    )
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "setting-unreadable", status=2)
    unchanged(repo, before)
    assert not scanner_ran(repo)


def test_a_failed_read_of_the_merged_tree_is_not_an_absent_path(branch_repo: Repo) -> None:
    repo = branch_repo
    before = exact_ref(repo.path, "github-main")
    path_shim(
        repo,
        "git",
        'case "$1 $2" in "cat-file -t") case "$3" in *:notes/maintainer-log.md) exit 128 ;;'
        " esac ;; esac\n"
        'if [ "$1" = ls-tree ]; then for last do :; done;'
        ' [ "$last" = notes/maintainer-log.md ] && exit 128; fi',
    )
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "git-read-failed", status=2)
    unchanged(repo, before)


def test_a_failed_worktree_listing_moves_no_ref(branch_repo: Repo) -> None:
    repo = branch_repo
    before = exact_ref(repo.path, "github-main")
    path_shim(repo, "git", 'if [ "$1 $2" = "worktree list" ]; then exit 128; fi')
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "git-read-failed", status=2)
    unchanged(repo, before)


@pytest.mark.parametrize(
    "key,value",
    [("healthos.githubExclude", "notes/a\nnotes/b"), ("healthos.sourceBranch", "ma\tin")],
)
def test_configured_values_with_control_characters_stop_the_build(
    branch_repo: Repo, key: str, value: str
) -> None:
    branch_repo.git("config", "--add", key, value)
    before = exact_ref(branch_repo.path, "github-main")
    result = branch_repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "setting-has-control-characters", status=2)
    unchanged(branch_repo, before)


def test_hook_refuses_when_the_release_notes_folder_cannot_be_read(repo: Repo) -> None:
    """A failed read once counted as 'no release-notes folder' and skipped the notes check."""
    repo.git("switch", "--detach")
    repo.commit(
        "release",
        {
            "pyproject.toml": '[project]\nname = "x"\nversion = "0.4.0"\n',
            "docs/release-notes/v0.3.9.md": "Older notes\n",
        },
    )
    commit = repo.git("rev-parse", "HEAD")
    repo.git("branch", "-f", "github-main", commit)
    record_gate(repo, commit)
    record_snapshot(repo, commit)  # every other check passes: only the notes rule is left
    git_shim(
        repo,
        'case "$*" in "cat-file -e "*:docs/release-notes|"ls-tree "*" -- docs/release-notes")'
        " exit 128 ;; esac",
    )
    ref = "refs/tags/v0.4.0"
    result = push(repo, f"{ref} {commit} {ref} {'0' * 40}\n")
    assert refused(result, "pre-push", "notes-unreadable", status=1)


# --- 3. refusal output ---------------------------------------------------------------------------


def test_reference_refusal_prints_no_matching_line(branch_repo: Repo) -> None:
    repo = branch_repo
    repo.commit("fixture", {"README.md": f"See maintainer-log.md beside {SENTINEL}\n"})
    before = exact_ref(repo.path, "github-main")
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "excluded-references", status=1)
    assert "--allow-references" in result.stderr
    quiet(result, SENTINEL, "README.md:")
    assert SENTINEL in diagnostics(repo, result)
    unchanged(repo, before)
    waived = repo.run("github_snapshot.sh", "--allow-references")
    assert waived.returncode == 0, waived.stderr
    quiet(waived, SENTINEL)


def test_forbidden_marker_in_a_path_is_not_printed(branch_repo: Repo) -> None:
    repo = branch_repo
    path = f"notes/private-host-fixture-{SENTINEL}.txt"
    repo.commit("fixture", {path: "public text\n"})
    result = repo.run("github_snapshot.sh", "--dry-run", "--allow-references")
    assert refused(result, "github_snapshot", "forbidden-pattern", status=1)
    quiet(result, SENTINEL, "private-host-fixture")
    assert path in diagnostics(repo, result)


def test_conflict_refusal_names_no_private_branch_or_path(branch_repo: Repo) -> None:
    repo = branch_repo
    branch = f"eklenti/{SENTINEL}"
    repo.git("config", "--replace-all", "healthos.githubExtension", branch)
    repo.git("switch", "-q", "-c", branch, "main")
    repo.commit("extension", {f"app/{SENTINEL}_conflict.py": "VALUE = 3\n"})
    repo.git("switch", "-q", "main")
    repo.commit("source", {f"app/{SENTINEL}_conflict.py": "VALUE = 2\n"})
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "extension-conflict", status=2)
    quiet(result, SENTINEL)
    assert f"app/{SENTINEL}_conflict.py" in diagnostics(repo, result)


def test_heads_refusal_prints_no_revision_or_file_name(branch_repo: Repo) -> None:
    repo = branch_repo
    name = f"migrations/versions/m0002_{SENTINEL}.py"
    repo.commit("migration", {name: MIGRATION.format(rev=f"{SENTINEL}9", down='"0001"')})
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert refused(result, "github_snapshot", "alembic-heads", status=2)
    assert "has 2 Alembic heads" in result.stderr
    quiet(result, SENTINEL)
    assert f"alembic head: {SENTINEL}9 " in diagnostics(repo, result)


@pytest.mark.parametrize("finding", ["data", "location"])
def test_data_and_location_findings_name_counts_only(branch_repo: Repo, finding: str) -> None:
    repo = branch_repo
    path = f"exports/{SENTINEL}.csv" if finding == "data" else f"docs/{SENTINEL}.md"
    content = "a,b\n" if finding == "data" else f"Start: {LAT}, {LON}\n"
    repo.commit("fixture", {path: content})
    result = repo.run("github_snapshot.sh", "--dry-run", "--allow-references")
    assert refused(result, "github_snapshot", "data-files" if finding == "data" else "locations")
    expected = "data file, extension .csv: 1" if finding == "data" else "location, "
    assert expected in diagnostics(repo, result)
    quiet(result, SENTINEL, LAT)
    assert SENTINEL in diagnostics(repo, result) and LAT not in diagnostics(repo, result)


@pytest.mark.parametrize("case", ["references", "lock", "data", "heads"])
def test_a_refused_build_prints_only_its_reason_on_both_streams(
    branch_repo: Repo, case: str
) -> None:
    """The review (exclusions, extensions, message, diff stat) appears only after success."""
    repo = branch_repo
    if case == "references":
        repo.commit("fixture", {"README.md": "See maintainer-log.md\n"})
    elif case == "lock":
        (common_dir(repo) / "healthos-snapshot-audit/builder.lock").mkdir(parents=True)
    elif case == "data":
        repo.commit("fixture", {"exports/day.csv": "a,b\n"})
    else:
        repo.commit(
            "fixture", {"migrations/versions/m9.py": MIGRATION.format(rev="9", down='"0001"')}
        )
    result = repo.run("github_snapshot.sh")
    # Exactly one line of the exact table shape, nothing on stdout (support/refusals.py).
    code = {
        "references": "excluded-references",
        "lock": "builder-locked",
        "data": "data-files",
        "heads": "alembic-heads",
    }[case]
    assert refused(result, "github_snapshot", code)
    for review in ("excluded:", "merged:", "commit message", "diff ", "maintainer-log", "eklenti"):
        assert review not in result.stdout + result.stderr


def test_a_successful_build_prints_its_review(branch_repo: Repo) -> None:
    for arguments in (("--dry-run",), ()):
        result = branch_repo.run("github_snapshot.sh", *arguments)
        assert result.returncode == 0, result.stderr
        for review in (
            "merged: extension 1 @",
            "excluded: notes/maintainer-log.md",
            "commit message:",
        ):
            assert review in result.stdout
        assert "diff main -> snapshot:" in result.stdout
    assert "snapshot receipt: " in result.stdout and "github-main -> " in result.stdout


@pytest.mark.parametrize(
    "case,output,status",
    [
        ("fails-after-output", "64\\0", 3),
        ("cut-off-last-value", "6", 0),
        ("absent-with-output", "64\\0", 1),
    ],
)
def test_the_checkers_settings_are_read_completely(
    branch_repo: Repo, case: str, output: str, status: int
) -> None:
    """The checker's own reader keeps the shell's rule: complete output or no build."""
    repo = branch_repo
    repo.git("config", "--local", "healthos.githubDataJsonLimit", "64")
    repo.commit("fixture", {"exports/data.json": "{" + " " * 70 + "}"})
    path_shim(
        repo,
        "git",
        'if [ "$1 $2" = "config --local" ]; then case " $* " in'
        f" *\" healthos.githubDataJsonLimit \"*) printf '{output}'; exit {status} ;; esac; fi",
    )
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert refused(result, "github_snapshot", "setting-unreadable", status=2), case
    assert "healthos.githubDataJsonLimit" in repo.diagnostics(result)
    assert not scanner_ran(repo)


def test_diagnostic_file_is_owner_only_and_never_follows_a_link(
    branch_repo: Repo, tmp_path: Path
) -> None:
    repo = branch_repo
    folder = common_dir(repo) / "healthos-snapshot-diagnostics"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    repo.commit("fixture", {"README.md": f"See maintainer-log.md beside {SENTINEL}\n"})
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "excluded-references", status=1)
    assert "[details:" not in result.stderr
    assert not list(folder.iterdir())
    folder.chmod(0o700)
    outside = tmp_path / "elsewhere.log"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for offset in range(0, 3):
        name = folder / f"{stamp}-{offset}.log"
        name.symlink_to(outside)
    assert checks.witness("x\n", str(folder / f"{stamp}-1.log")) == ""
    assert not outside.exists()


def test_private_ref_reaching_a_push_is_written_to_a_protected_file_only(repo: Repo) -> None:
    published = repo.git("rev-parse", "HEAD")
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", "file:///srv/private.git")
    repo.commit("private fixture", {"private.txt": "fixture\n"})
    private_ref = f"refs/heads/{SENTINEL}-topic"
    repo.git("update-ref", private_ref, "HEAD")
    repo.git("switch", "--detach")
    repo.git("update-ref", "refs/heads/main", published)
    repo.commit("candidate", {"pyproject.toml": '[project]\nversion = "9.0.0"\n'})
    candidate = repo.git("rev-parse", "HEAD")
    record_gate(repo, candidate)
    result = push(
        repo, f"refs/heads/github-main {candidate} refs/heads/snapshot/v9.0.0 {published}\n"
    )
    assert refused(result, "pre-push", "private-commits", status=1)
    assert (
        "1 new private commit(s)" in result.stderr and "scripts/github_snapshot.sh" in result.stderr
    )
    quiet(result, SENTINEL, candidate)
    assert private_ref in diagnostics(repo, result)


@pytest.mark.parametrize("kind", ["candidate", "tag"])
def test_unvalidated_version_text_is_not_printed(repo: Repo, kind: str) -> None:
    repo.git("switch", "--detach")
    version = f"9.0.0-{SENTINEL}"
    repo.commit("version", {"pyproject.toml": f'[project]\nversion = "{version}"\n'})
    commit = repo.git("rev-parse", "HEAD")
    repo.git("branch", "-f", "github-main", commit)
    record_gate(repo, commit)
    if kind == "candidate":
        update = f"refs/heads/github-main {commit} refs/heads/snapshot/v9.0.0 {'0' * 40}\n"
    else:
        update = f"refs/tags/v9.0.0 {commit} refs/tags/v9.0.0 {'0' * 40}\n"
    result = push(repo, update)
    assert refused(result, "pre-push", "version-mismatch", status=1)
    quiet(result, SENTINEL)


# --- 4. transfer ---------------------------------------------------------------------------------


@pytest.fixture
def builder(tmp_path: Path) -> Builder:
    return enroll(tmp_path / "keys")


def chain(tmp_path: Path, builder: Builder) -> tuple[Repo, list[str]]:
    """A clone with a published base and two new snapshot commits after it."""
    home = tmp_path / "home"
    home.mkdir()
    clone = Repo(tmp_path / "clone", home)
    clone.path.mkdir()
    clone.git("-c", "init.defaultBranch=main", "init", "-q")
    for key, value in {"user.name": "T", "user.email": "t@example.invalid"}.items():
        clone.git("config", key, value)
    configure(clone, builder)
    oids = []
    for number in range(3):
        clone.commit(f"snapshot {number}", {"README.md": f"Synthetic {number}\n"})
        oids.append(clone.git("rev-parse", "HEAD"))
    return clone, oids


def envelope_file(clone: Repo, builder: Builder, folder: Path, oid: str) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / f"{oid}.json"
    payload = receipts.encode_payload(payload_for(clone, oid))
    path.write_bytes(envelope_for(builder.key, payload))
    return path


def stored(clone: Repo, *oids: str) -> list[bool]:
    return [store_path(clone, oid).exists() for oid in oids]


def test_import_with_a_tip_stores_only_a_complete_transfer(
    tmp_path: Path, builder: Builder
) -> None:
    clone, (base, middle, tip) = chain(tmp_path, builder)
    transfer = tmp_path / "transfer"
    tip_record = envelope_file(clone, builder, transfer, tip)
    # The tip's record alone verifies, but says nothing about the commit before it.
    result = run_tool(clone, "import", "--base", base, "--tip", tip, str(tip_record))
    assert (
        refused(result, "github_snapshot_receipt", "transfer-incomplete", status=1)
        and "1 commit(s) between the base and the tip lack" in result.stderr
    )
    quiet(result, middle, tip, str(transfer))
    assert f"no receipt: {middle}" in named_details(clone, result.stderr.splitlines()[-1])
    assert stored(clone, middle, tip) == [False, False]
    middle_record = envelope_file(clone, builder, transfer, middle)
    result = run_tool(
        clone, "import", "--base", base, "--tip", tip, str(tip_record), str(middle_record)
    )
    assert result.returncode == 0, result.stderr
    assert stored(clone, middle, tip) == [True, True]
    assert "complete: every commit between the base and the tip" in result.stdout
    quiet(result, middle, tip, str(transfer))


def test_import_refuses_a_record_outside_the_transfer_and_a_foreign_base(
    tmp_path: Path, builder: Builder
) -> None:
    clone, (base, middle, tip) = chain(tmp_path, builder)
    transfer = tmp_path / "transfer"
    unrelated = clone.git("commit-tree", f"{base}^{{tree}}", "-m", "Unrelated root")
    records = [str(envelope_file(clone, builder, transfer, oid)) for oid in (middle, tip)]
    stray = str(envelope_file(clone, builder, transfer, unrelated))
    result = run_tool(clone, "import", "--base", base, "--tip", tip, *records, stray)
    assert refused(result, "github_snapshot_receipt", "transfer-extra-record", status=1)
    assert "record 3 names a commit that is not between the base and the tip" in result.stderr
    assert stored(clone, unrelated, middle, tip) == [False, False, False]
    # The base itself is outside base..tip too: its record is refused the same way.
    base_record = str(envelope_file(clone, builder, transfer, base))
    result = run_tool(clone, "import", "--base", base, "--tip", tip, base_record, *records)
    assert refused(result, "github_snapshot_receipt", "transfer-extra-record", status=1)
    assert "record 1 names a commit that is not between the base and the tip" in result.stderr
    assert stored(clone, base, middle, tip) == [False, False, False]
    result = run_tool(clone, "import", "--base", unrelated, "--tip", tip, *records)
    assert refused(result, "github_snapshot_receipt", "transfer-not-descendant", status=1)
    assert run_tool(clone, "import", "--base", base, *records).returncode == 1


def test_import_without_a_base_needs_every_reachable_commit(
    tmp_path: Path, builder: Builder
) -> None:
    clone, oids = chain(tmp_path, builder)
    transfer = tmp_path / "transfer"
    records = [str(envelope_file(clone, builder, transfer, oid)) for oid in oids]
    result = run_tool(clone, "import", "--tip", oids[-1], *records[1:])
    assert result.returncode == 1
    assert f"no receipt: {oids[0]}" in named_details(clone, result.stderr.splitlines()[-1])
    assert run_tool(clone, "import", "--tip", oids[-1], *records).returncode == 0


def test_an_interrupted_import_is_completed_by_running_it_again(
    tmp_path: Path, builder: Builder
) -> None:
    """Records are stored one after another; a retry finds the stored ones identical."""
    clone, (base, middle, tip) = chain(tmp_path, builder)
    transfer = tmp_path / "transfer"
    records = [str(envelope_file(clone, builder, transfer, oid)) for oid in (middle, tip)]
    assert run_tool(clone, "import", records[0]).returncode == 0  # as if cut off after one
    assert stored(clone, middle, tip) == [True, False]
    result = run_tool(clone, "import", "--base", base, "--tip", tip, *records)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:2] == ["present: record 1 of 2", "stored: record 2 of 2"]
    assert stored(clone, middle, tip) == [True, True]


def test_two_different_records_for_one_commit_store_nothing(
    tmp_path: Path, builder: Builder
) -> None:
    clone, (_, _, tip) = chain(tmp_path, builder)
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    for path, scanner in ((first, "8.30.1"), (second, "8.30.2")):
        payload = receipts.encode_payload(payload_for(clone, tip, scanner=scanner))
        path.write_bytes(envelope_for(builder.key, payload))
    result = run_tool(clone, "import", str(first), str(second))
    assert refused(result, "github_snapshot_receipt", "record-duplicate", status=1)
    assert "record 2 differs from an earlier record for the same commit" in result.stderr
    quiet(result, tip, "second.json")
    assert stored(clone, tip) == [False]


# The transfer script, run as each account would run it, against fixture repositories.

TRANSFER = ROOT / "scripts/github_snapshot_transfer.py"
TRANSFER_CODES = {
    "recorded-id": "published-mismatch",
    "unreadable": "staged-unreadable",
    "bundle": "unbundle-failed",  # a cut pack passes `bundle verify`; unbundling finds it
    "missing-receipt": "import-refused",
    "checked-out": "branch-checked-out",
    "verifier": "import-incomplete",
    "moved-meanwhile": "update-unconfirmed",
}
STAGE_CODES = {
    "not-empty": "directory-not-empty",
    "open-to-others": "directory-unusable",
    "unknown-published": "published-id-unknown",
}


def install_transfer(repo: Repo) -> None:
    shutil.copy(TRANSFER, repo.path / "scripts/github_snapshot_transfer.py")


def transfer_step(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", "-I", str(repo.path / "scripts/github_snapshot_transfer.py"), *args],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def snapshot(repo: Repo, text: str) -> str:
    repo.write("README.md", text)
    repo.git("commit", "-q", "-m", "source change", "--", "README.md")
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    return exact_ref(repo.path, "github-main")


def handoff(branch_repo: Repo, tmp_path: Path) -> tuple[Repo, Repo, Path, str, list[str]]:
    """Builder with published S1 and new S2, S3; a publishing clone at S1; an empty transfer dir."""
    builder = branch_repo
    install_transfer(builder)
    published = snapshot(builder, "HealthOS one\n")
    home = tmp_path / "publisher-home"
    (home / "bin").mkdir(parents=True)
    publisher = Repo(tmp_path / "publisher", home)
    publisher.env["PATH"] = f"{home / 'bin'}:{publisher.env['PATH']}"
    publisher.path.mkdir()
    publisher.git("-c", "init.defaultBranch=main", "init", "-q")
    publisher.git("fetch", "-q", str(builder.path), "github-main:github-main")
    trust = builder.git("config", "healthos.snapshotTrustDir")
    publisher.git("config", "--local", "healthos.snapshotTrustDir", trust)
    install_stand_in(publisher.path / "scripts/github_snapshot_receipt.py")
    install_transfer(publisher)
    new = [snapshot(builder, "HealthOS two\n"), snapshot(builder, "HealthOS three\n")]
    directory = tmp_path / "transfer"
    directory.mkdir(mode=0o750)
    directory.chmod(0o750)
    return builder, publisher, directory, published, new


def test_transfer_moves_the_branch_only_after_every_step(branch_repo: Repo, tmp_path: Path) -> None:
    builder, publisher, directory, published, (second, third) = handoff(branch_repo, tmp_path)
    staged = transfer_step(builder, "stage", "--published", published, "--dir", str(directory))
    assert staged.returncode == 0, staged.stderr
    folder = directory.stat()
    for path in directory.iterdir():
        info = path.stat()
        assert stat.S_IMODE(info.st_mode) == 0o640 and info.st_gid == folder.st_gid, path
    ledger_file = store_path(builder, third)
    assert stat.S_IMODE(ledger_file.stat().st_mode) == 0o600  # the ledger itself stays private
    result = transfer_step(publisher, "receive", "--published", published, "--dir", str(directory))
    assert result.returncode == 0, result.stderr
    assert exact_ref(publisher.path, "github-main") == third
    assert run_tool(publisher, "verify", second, third).returncode == 0


def refuse_receive(
    branch_repo: Repo, tmp_path: Path, break_step: str
) -> tuple[Repo, subprocess.CompletedProcess[str], str, list[str]]:
    builder, publisher, directory, published, new = handoff(branch_repo, tmp_path)
    staged = transfer_step(builder, "stage", "--published", published, "--dir", str(directory))
    assert staged.returncode == 0, staged.stderr
    records = sorted(directory.glob("receipt-*.json"))
    recorded = published
    if break_step == "recorded-id":
        # The operator's record names a commit this clone holds that is not github-main.
        recorded = publisher.git("rev-parse", "github-main~1")
    elif break_step == "unreadable":
        records[0].chmod(0)
    elif break_step == "bundle":
        bundle = directory / "snapshot.bundle"
        bundle.write_bytes(bundle.read_bytes()[:-200])
    elif break_step == "missing-receipt":
        records[-1].unlink()
    elif break_step == "checked-out":
        publisher.git("worktree", "add", "-q", str(tmp_path / "checked-out"), "github-main")
    elif break_step == "verifier":
        (publisher.path / "scripts/github_snapshot_receipt.py").write_text("raise SystemExit(0)\n")
    elif break_step == "moved-meanwhile":
        real = shutil.which("git")
        shim = Path(publisher.env["HOME"]) / "bin/git"
        shim.write_text(
            f'#!/bin/sh\nif [ "$1" = update-ref ]; then "{real}" update-ref '
            f'refs/heads/github-main "{new[0]}"; fi\nexec "{real}" "$@"\n'
        )
        shim.chmod(0o755)
    result = transfer_step(publisher, "receive", "--published", recorded, "--dir", str(directory))
    return publisher, result, published, new


@pytest.mark.parametrize(
    "break_step",
    [
        "recorded-id",
        pytest.param(
            "unreadable",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0 file"),
        ),
        "bundle",
        "missing-receipt",
        "checked-out",
        "verifier",
        "moved-meanwhile",
    ],
)
def test_a_failed_transfer_step_leaves_the_branch_where_it_was(
    branch_repo: Repo, tmp_path: Path, break_step: str
) -> None:
    publisher, result, published, new = refuse_receive(branch_repo, tmp_path, break_step)
    # The line says what github-main is: unchanged, or (moved-meanwhile) moved by another writer.
    assert refused(result, "github_snapshot_transfer", TRANSFER_CODES[break_step], status=1)
    moved = break_step == "moved-meanwhile"
    states = printed_states("github_snapshot_transfer", result.stderr)
    assert states == ["branch-elsewhere" if moved else "branch-at-start"]
    expected = new[0] if moved else published
    assert exact_ref(publisher.path, "github-main") == expected
    assert exact_ref(publisher.path, "github-main") != new[-1]
    if break_step not in ("moved-meanwhile", "verifier"):
        assert stored(publisher, *new) == [False, False]


def test_receive_again_completes_an_interrupted_import(branch_repo: Repo, tmp_path: Path) -> None:
    builder, publisher, directory, published, new = handoff(branch_repo, tmp_path)
    assert (
        transfer_step(
            builder, "stage", "--published", published, "--dir", str(directory)
        ).returncode
        == 0
    )
    # As if an earlier receive was cut off after storing the objects and one record.
    publisher.git("bundle", "unbundle", str(directory / "snapshot.bundle"))
    first = sorted(directory.glob("receipt-*.json"))[0]
    assert run_tool(publisher, "import", str(first)).returncode == 0
    assert exact_ref(publisher.path, "github-main") == published
    result = transfer_step(publisher, "receive", "--published", published, "--dir", str(directory))
    assert result.returncode == 0, result.stderr
    assert "present: record 1 of 2" in result.stdout
    assert exact_ref(publisher.path, "github-main") == new[-1]


@pytest.mark.parametrize("problem", ["not-empty", "open-to-others", "unknown-published"])
def test_stage_refuses_and_leaves_nothing_usable(
    branch_repo: Repo, tmp_path: Path, problem: str
) -> None:
    builder, _, directory, published, new = handoff(branch_repo, tmp_path)
    if problem == "not-empty":
        (directory / "left-over").write_text("x\n")
    elif problem == "open-to-others":
        directory.chmod(0o755)
    else:
        published = "1" * 40
    result = transfer_step(builder, "stage", "--published", published, "--dir", str(directory))
    assert refused(result, "github_snapshot_transfer", STAGE_CODES[problem], status=1)
    assert not list(directory.glob("receipt-*.json"))
    assert not (directory / "snapshot.bundle").exists()


def test_documented_transfer_verifies_before_any_branch_moves() -> None:
    text = (ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    release = text.split("*Each release.*", 1)[1].split("*Recovery.*", 1)[0]
    assert "needs no protection" not in release
    assert "github_snapshot_transfer.py stage --published" in release
    assert "github_snapshot_transfer.py receive --published" in release
    assert "fetch <dir>/snapshot.bundle github-main:github-main" not in release
    assert "operator's assertion" in release


@pytest.mark.skipif(
    not (ROOT / "docs/BRANCHES.md").exists(),
    reason="the maintainer's branch document is left out of the public tree",
)
def test_maintainer_branch_document_names_the_transfer() -> None:
    branches = (ROOT / "docs/BRANCHES.md").read_text(encoding="utf-8")
    assert "github_snapshot_transfer.py receive" in branches
    assert "newly reachable" in branches


# --- 5. deadlines --------------------------------------------------------------------------------


def stalled(path: Path, pid_file: Path, condition: str) -> None:
    """A program that records its process ID and stalls when `condition` holds."""
    real = shutil.which(path.name) or receipts.SSH_KEYGEN
    path.write_text(
        f'#!/bin/sh\nif {condition}; then echo $$ > "{pid_file}"; exec sleep 40; fi\n'
        f'exec "{real}" "$@"\n'
    )
    path.chmod(0o755)


def ended(pid_file: Path) -> None:
    pid = int(pid_file.read_text())
    for _ in range(50):
        if not running(pid):  # gone, or a zombie that a non-reaping PID 1 keeps listed
            return
        time.sleep(0.1)
    pytest.fail(f"the stalled helper {pid} still runs")


def timed(clone: Repo, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["python3", "-I", str(stand_in_for(clone)), *args],
            cwd=clone.path,
            env=clone.env,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the verifier did not refuse within 25 seconds")


def test_a_stalled_signature_check_refuses_and_is_ended(tmp_path: Path, builder: Builder) -> None:
    clone, oids = chain(tmp_path, builder)
    store_path(clone, oids[0]).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    record = envelope_file(clone, builder, tmp_path / "t", oids[0])
    store_path(clone, oids[0]).write_bytes(record.read_bytes())
    program = Path(clone.env["HOME"]) / "ssh-keygen"
    pid = tmp_path / "pid"
    stalled(program, pid, '[ "$1 $2" = "-Y verify" ]')
    clone.env.update(FIXTURE_SSH_KEYGEN=str(program), FIXTURE_DEADLINE="1")
    result = timed(clone, "verify", oids[0])
    assert receipt_refusal(clone, result) == {oids[0]: "signature-timeout"}
    ended(pid)


def test_a_stalled_git_walk_refuses_and_is_ended(tmp_path: Path, builder: Builder) -> None:
    clone, oids = chain(tmp_path, builder)
    bin_dir = Path(clone.env["HOME"]) / "bin"
    bin_dir.mkdir()
    pid = tmp_path / "pid"
    stalled(bin_dir / "git", pid, 'case " $* " in *" rev-list --stdin "*) true ;; *) false ;; esac')
    clone.env.update(PATH=f"{bin_dir}:{clone.env['PATH']}", FIXTURE_DEADLINE="1")
    result = timed(clone, "check-push", stdin=f"push {oids[-1]}\n")
    assert refused(result, "github_snapshot_receipt", "enumerate-failed", status=1)
    assert "git-timeout" in named_details(clone, result.stderr)
    ended(pid)


def test_a_stalled_hook_scan_refuses_and_ends_every_child(repo: Repo, tmp_path: Path) -> None:
    hook = repo.path / "scripts/hooks/pre-push"
    text = hook.read_text()
    hook.write_text(text.replace("HOOK_SECONDS=600", "HOOK_SECONDS=3"))
    pid = tmp_path / "pid"
    scanner = Path(repo.env["HOME"]) / "bin/gitleaks"
    scanner.write_text(f'#!/bin/sh\necho $$ > "{pid}"\nexec sleep 40\n')
    scanner.chmod(0o755)
    base = repo.git("rev-parse", "main")
    oid = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    started = time.monotonic()
    try:
        result = push(repo, f"refs/heads/github-main {oid} refs/heads/main {base}\n", timeout=30)
    except subprocess.TimeoutExpired:
        pytest.fail("the hook did not refuse within 30 seconds")
    assert refused(result, "pre-push", "deadline-exceeded", status=1)
    assert time.monotonic() - started < 25
    ended(pid)
    assert "HOOK_SECONDS=600" in text


def test_a_grandchild_of_a_stalled_helper_is_ended_with_its_group(
    repo: Repo, tmp_path: Path
) -> None:
    """The supervisor ends the hook's process group; a helper's own children in that group too.

    A descendant that leaves the group (its own session) is ended only if its parent does it.
    """
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_text(hook.read_text().replace("HOOK_SECONDS=600", "HOOK_SECONDS=3"))
    child, grandchild = tmp_path / "child", tmp_path / "grandchild"
    scanner = Path(repo.env["HOME"]) / "bin/gitleaks"
    scanner.write_text(
        f'#!/bin/sh\nsleep 40 &\necho $! > "{grandchild}"\necho $$ > "{child}"\nexec sleep 40\n'
    )
    scanner.chmod(0o755)
    base = repo.git("rev-parse", "main")
    oid = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    result = push(repo, f"refs/heads/github-main {oid} refs/heads/main {base}\n", timeout=30)
    assert refused(result, "pre-push", "deadline-exceeded", status=1)
    ended(child)
    ended(grandchild)


def test_a_stalled_builder_scan_refuses(branch_repo: Repo, tmp_path: Path) -> None:
    repo = branch_repo
    tree = repo.git("rev-parse", "HEAD^{tree}")
    scanner = Path(repo.env["HOME"]) / "bin/gitleaks"
    scanner.write_text("#!/bin/sh\nexec sleep 40\n")
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
        "import github_snapshot_checks as checks\n"
        "checks.SCAN_SECONDS = 1\n"
        f"checks.REFUSAL = {str(tmp_path / 'refusal')!r}\n"
        "entries = []\n"
        f"for line in checks.git('ls-tree', '-r', '-z', {tree!r}).split(b'\\0'):\n"
        "    if line:\n"
        "        meta, path = line.split(b'\\t', 1)\n"
        "        entries.append((b'blob', meta.split()[2], path))\n"
        "checks.scan_tree(entries)\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo.path,
            env=repo.env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the builder scan did not stop within 25 seconds")
    assert result.returncode == 1 and (tmp_path / "refusal").read_text() == "gitleaks-timeout 0\n"


# --- 6. builder digest, end to end ---------------------------------------------------------------


@pytest.mark.parametrize("name", receipts.BUILDER_FILES)
def test_a_benign_change_to_a_builder_file_is_refused_end_to_end(
    branch_repo: Repo, name: str
) -> None:
    repo = branch_repo
    assert repo.run("github_snapshot.sh").returncode == 0
    assert run_tool(repo, "verify", "github-main").returncode == 0
    path = repo.path / name
    comment = "\n# benign comment\n"
    if path.exists():
        path.write_text(path.read_text() + comment)
    else:  # absent scanner policy files are recorded as absent; adding one changes the release
        path.write_text("[extend]\nuseDefault = true\n" if name.endswith(".toml") else "")
    repo.write("README.md", "HealthOS, next release\n")
    repo.git("commit", "-q", "-m", "source change", "--", "README.md")
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    outcome = run_tool(repo, "verify", "github-main")
    tip = exact_ref(repo.path, "github-main")
    assert receipt_refusal(repo, outcome) == {tip: "builder-not-enrolled"}


def test_the_hook_programs_in_single_quotes_are_whole() -> None:
    """An apostrophe in a single-quoted program would end it early and the hook could run on."""
    text = (ROOT / "scripts/hooks/pre-push").read_text(encoding="utf-8")
    supervisor = text.split("HOOK_SUPERVISOR='", 1)[1].split("\n'\n", 1)[0]
    blocks = [supervisor, *(part.split("\n'", 1)[0] for part in text.split("-c '\n")[1:])]
    assert len(blocks) >= 4
    for block in blocks:
        assert "'" not in block
        compile(block, "pre-push", "exec")
