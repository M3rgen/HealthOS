"""Attacks on the snapshot receipt check from the publishing account (review round 2).

Each test is something the publishing user can write or set. Disposable repositories, a local
bare receiver behind a fake ssh, fixture keys only; no network.
"""

import os
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest
from support.foreign_owner import owned_by_another_user
from support.refusals import refused
from support.snapshot_receipts import (
    RECEIPT_TOOL,
    envelope_for,
    payload_for,
    record_snapshot,
    refused_without_receipt,
    run_tool,
    store_path,
    write_record,
)
from test_branch_scripts import Repo
from test_github_publication import (
    SCANNER,
    git_push,
    installed_hook,
    push,
    record_gate,
    remote_refs,
    scanner,
)
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo

from scripts import github_snapshot_receipt as receipts

VERSION = '[project]\nname = "x"\nversion = "1.0.0"\n'


def has_object(receiver: Path, repo: Repo, oid: str) -> bool:
    found = subprocess.run(
        ["git", "--git-dir", str(receiver), "cat-file", "-e", f"{oid}^{{commit}}"],
        env=repo.env,
        capture_output=True,
        check=False,
    )
    return found.returncode == 0


def receipted_release(repo: Repo) -> tuple[Path, str, str]:
    """Receiver with the public base, builder snapshot S at version 1.0.0, private root X."""
    receiver = installed_hook(repo)
    repo.git("push", "--no-verify", "published", "github-main:main")
    repo.commit("version", {"pyproject.toml": VERSION})
    built = repo.run("github_snapshot.sh", "--no-extensions")
    assert built.returncode == 0, built.stderr
    snapshot = repo.git("rev-parse", "github-main")
    record_gate(repo, snapshot)
    # The whole private tree, maintainer notes included, under a fresh root.
    private = repo.git("commit-tree", "main^{tree}", "-m", "Private fixture root")
    assert "notes/maintainer-log.md" in repo.files(private)
    return receiver, snapshot, private


# --- B1: replacement objects ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["tag", "nested-tag", "custom-ref-base"])
def test_a_replaced_tag_cannot_stand_in_for_the_commit_that_is_sent(repo: Repo, kind: str) -> None:
    receiver, snapshot, private = receipted_release(repo)
    repo.git("tag", "-a", "-m", "Decoy", "decoy", snapshot)
    decoy = repo.git("rev-parse", "refs/tags/decoy")
    if kind == "nested-tag":
        repo.git("tag", "-a", "-m", "Inner", "inner", private)
        replaced = repo.git("rev-parse", "refs/tags/inner")
        repo.git("-c", "advice.nestedTag=false", "tag", "-a", "-m", "Release", "v1.0.0", "inner")
    else:
        repo.git("tag", "-a", "-m", "Release", "v1.0.0", private)
        replaced = repo.git("rev-parse", "refs/tags/v1.0.0")
    if kind == "custom-ref-base":
        repo.git("update-ref", f"refs/fixture-replace/{replaced}", decoy)
        repo.env["GIT_REPLACE_REF_BASE"] = "refs/fixture-replace/"
    else:
        repo.git("replace", "-f", replaced, decoy)
    assert repo.git("rev-parse", "refs/tags/v1.0.0^{commit}") == snapshot  # what Git shows
    before = remote_refs(receiver, repo)
    result = git_push(repo, "published", "refs/tags/v1.0.0")
    assert result.returncode != 0, result.stderr
    assert remote_refs(receiver, repo) == before
    assert not has_object(receiver, repo, private)


def test_a_replaced_branch_commit_is_checked_as_itself(repo: Repo) -> None:
    receiver, snapshot, private = receipted_release(repo)
    repo.git("replace", "-f", private, snapshot)
    repo.git("update-ref", "refs/heads/github-main", private)
    record_gate(repo, private)
    result = git_push(repo, "published", "github-main:refs/heads/main")
    assert result.returncode != 0
    assert not has_object(receiver, repo, private)


def test_a_graft_file_is_refused(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    update = f"refs/heads/github-main {tip} refs/heads/main {tip}\n"
    assert push(repo, update).returncode == 0
    graft = Path(repo.env["HOME"]) / "grafts"
    graft.write_text(f"{tip}\n")
    repo.env["GIT_GRAFT_FILE"] = str(graft)
    result = push(repo, update)
    assert refused(result, "pre-push", "receipts-invalid", status=1)
    assert "shallow-or-grafted" in repo.diagnostics(result)


# --- B2: no environment can make a self-owned trust folder acceptable ---------------------------


def test_shipped_verifier_refuses_a_self_owned_trust_whatever_the_environment(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    environment = {
        **repo.env,
        "HEALTHOS_SNAPSHOT_TRUST_TEST_UID": "4242",
        "HEALTHOS_SNAPSHOT_TRUST_DIR": "/",
        "GIT_CONFIG_PARAMETERS": "'healthos.snapshotTrustDir=/'",
    }
    result = subprocess.run(
        ["python3", "-I", str(RECEIPT_TOOL), "verify", tip],
        cwd=repo.path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1 and "belongs to the publishing account" in result.stderr


# --- B3: no program found on PATH decides ------------------------------------------------------


def fake_on_path(repo: Repo, name: str, body: str) -> None:
    path = Path(repo.env["HOME"]) / "bin" / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def test_a_fake_ssh_keygen_first_on_path_cannot_verify(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    issuer = "SHA256:" + "A" * 43
    payload = receipts.encode_payload(payload_for(repo, tip, issuer=issuer))
    dummy = "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n"
    write_record(repo, tip, receipts.encode_envelope(payload, dummy))
    fake_on_path(
        repo,
        "ssh-keygen",
        f'echo "Good \\"{receipts.NAMESPACE}\\" signature for {receipts.PRINCIPAL} '
        f'with ED25519 key {issuer}"',
    )
    result = run_tool(repo, "verify", tip)
    assert result.returncode == 1, result.stdout + result.stderr


def test_no_python3_on_path_takes_part_in_the_hook(repo: Repo) -> None:
    real = shutil.which("python3")
    assert real
    fake_on_path(repo, "python3", 'case " $* " in *" check-push "*) exit 0 ;; esac\nexit 97')
    tip = repo.git("rev-parse", "github-main")
    commit = repo.git("commit-tree", "main^{tree}", "-p", tip, "-m", "Unreceipted fixture")
    repo.git("update-ref", "refs/heads/github-main", commit)
    record_gate(repo, commit)
    result = push(repo, f"refs/heads/github-main {commit} refs/heads/main {tip}\n")
    assert refused_without_receipt(repo, result, commit, via="hook")


# --- B4: only enrolled builder releases ---------------------------------------------------------


def test_receipt_from_an_unenrolled_builder_release_is_refused(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    trust = Path(repo.git("config", "healthos.snapshotTrustDir"))
    builders = trust / "builders"
    if builders.exists():
        builders.chmod(0o644)
    builders.write_text(f"sha256:{'2' * 64}\n")
    builders.chmod(0o644)
    key = Path(repo.git("config", "healthos.snapshotSigningKey"))
    payload = receipts.encode_payload(payload_for(repo, tip, builder=f"sha256:{'1' * 64}"))
    write_record(repo, tip, envelope_for(key, payload))
    result = run_tool(repo, "verify", tip)
    assert result.returncode == 1 and "builder" in result.stderr, result.stderr


# --- N2: the candidate tree cannot choose the scanner configuration ----------------------------


@pytest.mark.skipif(SCANNER is None, reason="real gitleaks is required")
def test_candidate_scanner_configuration_cannot_hide_a_finding(repo: Repo) -> None:
    """The builder runs from its pinned, reviewed worktree; the candidate is the source branch."""
    assert SCANNER
    scanner(repo).unlink()
    scanner(repo).symlink_to(SCANNER)
    pinned = Repo(repo.path.parent / "pinned-builder", Path(repo.env["HOME"]))
    pinned.env = repo.env
    repo.git("worktree", "add", "-q", "--detach", str(pinned.path), "main")
    # Invented and nonfunctional; assembled at run time so this file passes the scanners.
    token = "gh" + "p_" + "aB3dE6gH9jK2mN5pQ8sT1vW4xY7zC0fD2gH5"
    repo.commit("leak", {"fixture.txt": f"value = {token}\n"})
    probe = pinned.run("github_snapshot.sh", "--source", "main", "--dry-run")
    assert probe.returncode == 1 and "gitleaks rejected" in probe.stderr
    allow = '[extend]\nuseDefault = true\n[allowlist]\npaths = ["fixture.txt"]\n'
    repo.commit("hide", {".gitleaks.toml": allow})
    before = repo.git("rev-parse", "github-main")
    result = pinned.run("github_snapshot.sh", "--source", "main", "--dry-run")
    assert result.returncode == 1 and "gitleaks rejected" in result.stderr, result.stdout
    assert repo.git("rev-parse", "github-main") == before


# --- N4: the trust folder itself is never a sticky shared folder --------------------------------


def test_a_sticky_world_writable_trust_folder_is_refused(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    trust = Path(repo.git("config", "healthos.snapshotTrustDir"))
    trust.chmod(0o1777)
    result = run_tool(repo, "verify", tip)
    assert result.returncode == 1, result.stderr
    assert store_path(repo, tip).exists() and os.access(trust, os.W_OK)


# --- siblings of B1 and B3 ----------------------------------------------------------------------


def test_verifier_peels_raw_pushed_ids_without_replacement(repo: Repo) -> None:
    """Even called with replacement objects active, check-push judges the object that is sent."""
    _, snapshot, private = receipted_release(repo)
    repo.git("tag", "-a", "-m", "Decoy", "decoy", snapshot)
    repo.git("tag", "-a", "-m", "Release", "v1.0.0", private)
    real = repo.git("rev-parse", "refs/tags/v1.0.0")
    repo.git("replace", "-f", real, repo.git("rev-parse", "refs/tags/decoy"))
    result = run_tool(repo, "check-push", stdin=f"push {real}\n")
    assert refused_without_receipt(repo, result, private)
    published = repo.git("rev-parse", f"{snapshot}^")
    control = run_tool(repo, "check-push", stdin=f"push {snapshot}\nexclude {published}\n")
    assert control.returncode == 0, control.stderr


def test_a_commit_object_that_does_not_match_its_id_is_refused(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    twin = repo.git("commit-tree", f"{tip}^{{tree}}", "-m", "Same tree, other bytes")
    other = subprocess.run(
        ["git", "cat-file", "commit", twin], cwd=repo.path, capture_output=True, check=True
    ).stdout
    objects = Path(repo.git("rev-parse", "--path-format=absolute", "--git-path", "objects"))
    loose = objects / tip[:2] / tip[2:]
    assert loose.is_file()  # an unpacked commit: Git reads the impostor below for its ID
    loose.unlink()
    loose.write_bytes(zlib.compress(b"commit %d\0" % len(other) + other))
    assert run_tool(repo, "verify", tip).returncode == 1  # Git's own parse refuses it here
    # cat-file --batch does not re-hash; the module does, for every commit it judges.
    monkeypatch.chdir(repo.path)
    for name, value in repo.env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(receipts.Refusal, match="^commits-unreadable$"):
        receipts.read_commits([tip])


def test_relative_object_directories_are_refused_before_the_receipt_check(repo: Repo) -> None:
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    update = f"refs/heads/github-main {tip} refs/heads/main {tip}\n"
    objects = Path(repo.git("rev-parse", "--path-format=absolute", "--git-path", "objects"))
    repo.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.path.relpath(objects, repo.path)
    result = push(repo, update)
    assert result.returncode == 1
    assert "GIT_ALTERNATE_OBJECT_DIRECTORIES: absolute paths are required" in result.stderr


def test_signature_program_must_belong_to_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = tmp_path / "ssh-keygen"
    own.write_text("#!/bin/sh\nexit 0\n")
    own.chmod(0o755)
    monkeypatch.setattr(receipts, "SSH_KEYGEN", str(own))
    # Root's own file is root's: run as root, the program goes to another user first.
    with owned_by_another_user(own), pytest.raises(receipts.Refusal, match="^verifier-unsafe$"):
        receipts.ssh_keygen()
    monkeypatch.setattr(receipts, "SSH_KEYGEN", str(tmp_path / "absent"))
    with pytest.raises(receipts.Refusal, match="^verifier-unsafe$"):
        receipts.ssh_keygen()


SYSTEM_PYTHON = Path("/usr/bin/python3")


@pytest.mark.skipif(not SYSTEM_PYTHON.exists(), reason="no /usr/bin/python3 here")
def test_verifier_runs_under_the_system_interpreter(repo: Repo) -> None:
    """The hook starts the verifier with /usr/bin/python3 (3.9 on macOS)."""
    compiled = subprocess.run(
        [str(SYSTEM_PYTHON), "-I", "-m", "py_compile", str(RECEIPT_TOOL)],
        capture_output=True,
        text=True,
        check=False,
        env={"PYTHONPYCACHEPREFIX": str(Path(repo.env["HOME"]) / "pycache")},
    )
    assert compiled.returncode == 0, compiled.stderr
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    result = run_tool(repo, "check-push", stdin=f"push {tip}\n", python=str(SYSTEM_PYTHON))
    assert result.returncode == 0, result.stderr
    repo.git(
        "update-ref",
        "refs/heads/github-main",
        repo.git("commit-tree", f"{tip}^{{tree}}", "-m", "x"),
    )
    other = repo.git("rev-parse", "github-main")
    result = run_tool(repo, "check-push", stdin=f"push {other}\n", python=str(SYSTEM_PYTHON))
    assert refused_without_receipt(repo, result, other)
