"""scripts/hooks/pre-push: only well-formed, version-matching release tags reach origin."""

import shutil
import subprocess
from pathlib import Path

import pytest
from support.refusals import refused
from support.release_tags import RELEASE_TAGS
from support.snapshot_receipts import record_snapshot
from test_branch_scripts import Repo
from test_github_publication import branch_repo as branch_repo
from test_github_publication import git_shim, push, record_gate
from test_github_publication import repo as repo
from test_github_publication import scanner as scanner_path


def scanner_log(repo: Repo) -> str:
    path = Path(repo.env["HOME"]) / "scanner-args"
    return path.read_text() if path.exists() else ""


def tagged(repo: Repo, version: str = "0.2.1", annotated: bool = False) -> tuple[str, str]:
    """A commit that carries pyproject ``version`` and is on the snapshot branch."""
    repo.git("switch", "--detach")
    repo.commit("release", {"pyproject.toml": f'[project]\nname = "x"\nversion = "{version}"\n'})
    commit = repo.git("rev-parse", "HEAD")
    repo.git("branch", "-f", "github-main", commit)
    name = f"refs/tags/v{version}"
    if annotated:
        repo.git("tag", "-a", "-m", "synthetic note", f"v{version}", commit)
        return name, repo.git("rev-parse", name)
    return name, commit


def line(ref: str, oid: str, remote: str = "0" * 40) -> str:
    return f"{ref} {oid} {ref} {remote}\n"


def test_well_formed_release_tag_needs_receipt_and_is_scanned(repo: Repo) -> None:
    ref, oid = tagged(repo)
    missing = push(repo, line(ref, oid))
    assert missing.returncode == 1 and "no CI gate receipt" in missing.stderr
    assert scanner_log(repo) == ""
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    result = push(repo, line(ref, oid))
    assert result.returncode == 0, result.stderr
    assert f"--log-opts={oid}\n" in scanner_log(repo)


def test_annotated_tag_message_is_scanned(repo: Repo) -> None:
    ref, oid = tagged(repo, annotated=True)
    commit = repo.git("rev-parse", f"{oid}^{{commit}}")
    record_gate(repo, commit)
    record_snapshot(repo, commit)
    result = push(repo, line(ref, oid))
    assert result.returncode == 0, result.stderr
    assert "stdin" in scanner_log(repo).splitlines()


def test_release_scans_the_peeled_commit_and_each_annotation(repo: Repo) -> None:
    _, inner = tagged(repo, version="0.2.2", annotated=True)
    commit = repo.git("rev-parse", f"{inner}^{{commit}}")
    ref = "refs/tags/v0.2.2"
    repo.git("-c", "advice.nestedTag=false", "tag", "-fa", "-m", "outer note", "v0.2.2", inner)
    outer = repo.git("rev-parse", ref)
    record_gate(repo, commit)
    record_snapshot(repo, commit)
    scanner_path(repo).write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/scanner-args"\n'
        'if [ "$1" = stdin ]; then cat >> "$HOME/tag-text"; fi\n'
    )
    result = push(repo, line(ref, outer))
    assert result.returncode == 0, result.stderr
    assert f"--log-opts={commit}\n" in scanner_log(repo)
    text = (Path(repo.env["HOME"]) / "tag-text").read_text()
    assert "outer note" in text and "synthetic note" in text


def test_release_refuses_when_tag_content_producer_fails(repo: Repo) -> None:
    ref, oid = tagged(repo, annotated=True)
    record_gate(repo, repo.git("rev-parse", f"{oid}^{{commit}}"))
    repo.env["FIXTURE_TAG_OID"] = oid
    git_shim(repo, 'if [ "$*" = "cat-file -p $FIXTURE_TAG_OID" ]; then exit 7; fi')
    result = push(repo, line(ref, oid))
    assert result.returncode == 1 and "cannot read or scan the annotation" in result.stderr
    assert "stdin" in scanner_log(repo).splitlines()


def test_scanner_failure_blocks_the_tag(repo: Repo) -> None:
    ref, oid = tagged(repo)
    record_gate(repo, oid)
    (Path(repo.env["HOME"]) / "bin/gitleaks").write_text("#!/bin/sh\nexit 1\n")
    result = push(repo, line(ref, oid))
    assert result.returncode == 1 and "gitleaks rejected" in result.stderr


@pytest.mark.parametrize("name, accepted", RELEASE_TAGS)
def test_release_tag_format(repo: Repo, name: str, accepted: bool) -> None:
    _, oid = tagged(repo, version=name[1:] if accepted else "1.2.3")
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    result = push(repo, line(f"refs/tags/{name}", oid))
    if accepted:
        assert result.returncode == 0, result.stderr
        assert f"--log-opts={oid}\n" in scanner_log(repo)
    else:
        message = (
            "invalid Git ref update record"
            if any(c.isspace() for c in name)
            else "GitHub accepts only"
        )
        assert result.returncode == 1 and message in result.stderr
        assert scanner_log(repo) == ""


@pytest.mark.parametrize("ref", ["refs/tags/v0.2.2", "refs/tags/v0.2.1.1"])
def test_tag_must_match_project_version(repo: Repo, ref: str) -> None:
    _, oid = tagged(repo, version="0.2.1")
    record_gate(repo, oid)
    result = push(repo, line(ref, oid))
    assert refused(result, "pre-push", "version-mismatch", status=1)


def test_tag_must_be_on_the_snapshot_branch(repo: Repo) -> None:
    ref, oid = tagged(repo)
    repo.commit("side", {"pyproject.toml": '[project]\nname = "x"\nversion = "0.2.1"\n# side\n'})
    side = repo.git("rev-parse", "HEAD")
    record_gate(repo, side)
    assert side != oid
    result = push(repo, line(ref, side))
    assert result.returncode == 1 and "not on the published snapshot branch" in result.stderr


def test_existing_release_tag_is_immutable(repo: Repo) -> None:
    ref, oid = tagged(repo)
    record_gate(repo, oid)
    result = push(repo, line(ref, oid, remote="1" * 40))
    assert result.returncode == 1 and "immutable" in result.stderr


def test_tag_cannot_come_from_a_differently_named_local_ref(repo: Repo) -> None:
    ref, oid = tagged(repo)
    record_gate(repo, oid)
    result = push(repo, f"refs/heads/github-main {oid} {ref} {'0' * 40}\n")
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr


def test_tag_deletion_is_refused(repo: Repo) -> None:
    ref, oid = tagged(repo)
    result = push(repo, f"(delete) {'0' * 40} {ref} {oid}\n")
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr


def test_real_gitleaks_accepts_stdin_mode(repo: Repo) -> None:
    """The hook's annotated-tag path relies on `gitleaks stdin`; keep that subcommand honest."""
    scanner = shutil.which("gitleaks")
    if scanner is None:
        pytest.skip("gitleaks is not installed")
    result = subprocess.run(
        [scanner, "stdin", "--redact", "--no-banner"],
        input="harmless tag note\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_tag_needs_its_release_notes_once_the_tree_has_them(repo: Repo) -> None:
    repo.git("switch", "--detach")
    repo.commit("notes", {"docs/release-notes/README.md": "synthetic\n"})
    ref, oid = tagged(repo, version="0.4.0")
    record_gate(repo, oid)
    missing = push(repo, line(ref, oid))
    assert missing.returncode == 1 and "has no release notes" in missing.stderr
    assert scanner_log(repo) == ""
    repo.commit("notes", {"docs/release-notes/v0.4.1.md": "Synthetic summary.\n"})
    ref, oid = tagged(repo, version="0.4.1")
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    result = push(repo, line(ref, oid))
    assert result.returncode == 0, result.stderr


def test_tree_without_release_notes_directory_keeps_the_old_rule(repo: Repo) -> None:
    ref, oid = tagged(repo, version="0.3.0")
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    assert push(repo, line(ref, oid)).returncode == 0
