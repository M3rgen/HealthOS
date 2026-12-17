"""Receiver evidence, ref input, and shared-history releases through pre-push."""

import os
import subprocess
import time
from pathlib import Path

import pytest
from support.refusals import GIT_PUSH_LINES, refused
from support.snapshot_receipts import record_snapshot
from test_branch_scripts import Repo
from test_github_publication import (
    GITHUB_URL,
    PRIVATE_URL,
    ZERO,
    git_push,
    git_shim,
    installed_hook,
    listed_ssh_probe,
    private_and_public_updates,
    push,
    record_gate,
    remote_refs,
    seed_disjoint_snapshot,
)
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo


@pytest.mark.parametrize("source", ["expression", "unicode-branch"])
def test_private_push_accepts_git_source_with_spaces(repo: Repo, source: str) -> None:
    installed_hook(repo)
    mirror = repo.path.parent / "mirror.git"
    repo.git("init", "--bare", str(mirror))
    repo.git("config", "--add", "healthos.privatePushUrl", mirror.as_uri())
    repo.env["LC_ALL"] = "en_US.UTF-8"
    repo.commit("fixture snapshot", {"fixture.txt": "fixture\n"})
    branch = "fixture\u2003topic"
    repo.git("branch", branch)
    ref = "HEAD^{/fixture snapshot}" if source == "expression" else branch
    dest = "refs/heads/fixture-topic" if source == "expression" else f"refs/heads/{branch}"
    result = git_push(repo, mirror.as_uri(), f"{ref}:{dest}")
    assert result.returncode == 0, result.stderr
    assert repo.git("--git-dir", str(mirror), "rev-parse", dest) == repo.git("rev-parse", "HEAD")


def test_hook_keeps_late_ref_update_with_inherited_tmout(repo: Repo) -> None:
    bad, good, oid = private_and_public_updates(repo)
    record_gate(repo, oid)
    repo.env["TMOUT"] = "1"
    reader, writer = os.pipe()
    with (
        os.fdopen(reader, "rb") as stream,
        subprocess.Popen(
            ["/bin/bash", "scripts/hooks/pre-push", "published", GITHUB_URL],
            stdin=stream,
            cwd=repo.path,
            env=repo.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process,
    ):
        with os.fdopen(writer, "wb", buffering=0) as delayed:
            delayed.write(good.encode())
            time.sleep(1.2)
            delayed.write(bad.encode())
        _, error = process.communicate(timeout=6)
    assert process.returncode == 1 and "GitHub accepts only" in error
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()


def test_ref_input_read_error_refuses_push(repo: Repo) -> None:
    directory = os.open(repo.path, os.O_RDONLY)
    try:
        result = subprocess.run(
            ["/bin/bash", "scripts/hooks/pre-push", "published", GITHUB_URL],
            stdin=directory,
            cwd=repo.path,
            env=repo.env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        os.close(directory)
    assert result.returncode == 1 and "cannot read the Git ref update list" in result.stderr


def test_listed_ssh_lookup_refuses_excess_output(repo: Repo) -> None:
    url = listed_ssh_probe(
        repo,
        'printf "hostname code.example.invalid\\nextra "\nhead -c 262144 /dev/zero | tr "\\000" x',
    )
    bad, _, _ = private_and_public_updates(repo)
    result = push(repo, bad, "mirror", url)
    assert result.returncode == 1 and "SSH configuration lookup exceeded 64 KiB" in result.stderr


@pytest.mark.parametrize(
    "command,reason",
    [
        ("exit 7", "failed"),
        ("sleep 20", "timed out after 15 seconds"),
        ("head -c 1048577 /dev/zero | tr '\\000' x", "exceeded 1 MiB"),
    ],
    ids=["failure", "deadline", "output-cap"],
)
def test_github_ref_listing_refuses_incomplete_results(
    repo: Repo, command: str, reason: str
) -> None:
    git_shim(repo, f'if [ "$1" = ls-remote ] && [ "$2" = -- ]; then\n{command}\nexit\nfi')
    _, update, oid = private_and_public_updates(repo)
    record_gate(repo, oid)
    started = time.monotonic()
    result = push(repo, update, timeout=19)
    assert result.returncode == 1 and f"GitHub receiver ref listing {reason}" in result.stderr
    if "timed out" in reason:
        assert 14.5 <= time.monotonic() - started < 19
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()


def test_github_lists_exact_push_address_once_with_closed_input(repo: Repo) -> None:
    repo.git("config", "remote.published.pushurl", GITHUB_URL)
    repo.git("config", "remote.published.url", "file:///srv/fetch.git")
    repo.env.update(GIT_TERMINAL_PROMPT="1", GIT_SSH_COMMAND="ssh 'fixed argument'")
    git_shim(
        repo,
        'if [ "$1" = ls-remote ]; then\n'
        "  if IFS= read -r line; then exit 8; fi\n"
        '  if [ "$2" = -- ]; then\n'
        '    printf "%s\\n" "$@" "$GIT_TERMINAL_PROMPT" "$GIT_SSH_COMMAND" >> "$HOME/listing"\n'
        "  fi\n"
        "fi",
    )
    _, update, oid = private_and_public_updates(repo)
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    result = push(repo, update * 2, "published")
    assert result.returncode == 0, result.stderr
    assert (Path(repo.env["HOME"]) / "listing").read_text().splitlines() == [
        "ls-remote",
        "--",
        GITHUB_URL,
        "0",
        "ssh 'fixed argument' -o BatchMode=yes",
    ]


def test_github_refuses_a_second_address_rewrite_before_listing(repo: Repo) -> None:
    receiver = installed_hook(repo)
    mirror = repo.path.parent / "mirror.git"
    repo.git("init", "-q", "--bare", str(mirror))
    address = "ssh://git@github.com:443/owner/project.git"
    repo.git("config", "remote.published.url", "fixture-push-alias")
    repo.git("config", f"url.{address}.pushInsteadOf", "fixture-push-alias")
    repo.git("push", "--no-verify", "published", "github-main:main")
    before = remote_refs(receiver, repo)
    repo.git("config", f"url.{mirror.as_uri()}.insteadOf", address)
    git_shim(
        repo,
        'if [ "$1" = ls-remote ] && [ "$2" = -- ]; then\n  touch "$HOME/listing"\n  exit 8\nfi',
    )
    record_gate(repo, repo.git("rev-parse", "github-main"))
    result = git_push(repo, "--dry-run", "published", "github-main:snapshot/v1.0.0")
    assert refused(result, "pre-push", "listing-unusable", allow=GIT_PUSH_LINES)
    assert address not in result.stderr and mirror.as_uri() not in result.stderr
    assert not (Path(repo.env["HOME"]) / "listing").exists()
    assert remote_refs(receiver, repo) == before
    assert remote_refs(mirror, repo) == ""


def test_github_accepts_a_common_ancestor_advertised_only_by_tag(repo: Repo) -> None:
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("switch", "dev")
    repo.commit("previous release fixture", {"public.txt": "fixture\n"})
    parent = repo.git("rev-parse", "dev")
    repo.git("tag", "-am", "Previous release", "fixture-published", parent)
    repo.git("push", repo.env["FIXTURE_LS_REMOTE"], "refs/tags/fixture-published")
    tip = repo.git("commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "New snapshot")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_gate(repo, tip)
    record_snapshot(repo, tip)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {ZERO}\n")
    assert result.returncode == 0, result.stderr


def test_shallow_clone_cannot_publish_to_github(repo: Repo) -> None:
    path = repo.path.parent / "shallow"
    repo.commit("published fixture", {"public.txt": "fixture\n"})
    repo.git("push", repo.env["FIXTURE_LS_REMOTE"], "main:main")
    repo.git("clone", "--depth=1", "--branch=main", repo.env["FIXTURE_LS_REMOTE"], str(path))
    shallow = Repo(path, Path(repo.env["HOME"]))
    shallow.env.update(repo.env)
    assert shallow.git("rev-parse", "--is-shallow-repository") == "true"
    oid = shallow.git("rev-parse", "HEAD")
    record_gate(shallow, oid)
    result = push(shallow, f"refs/heads/github-main {oid} refs/heads/main {ZERO}\n")
    assert result.returncode == 1 and "shallow repository" in result.stderr


def release_graph(repo: Repo, shared: bool) -> tuple[str, str, str]:
    """Create the public base and a private release source with shared or disjoint history."""
    public = repo.git("rev-parse", "github-main")
    if not shared:
        seed_disjoint_snapshot(repo)
        public = repo.git("rev-parse", "github-main")
    old_private = repo.git("rev-parse", "dev")
    repo.git("switch", "dev")
    repo.commit(
        "Prepare fixture release",
        {
            "pyproject.toml": '[project]\nversion = "1.0.0"\n',
            "notes/maintainer-log.md": "Synthetic private notes.\n",
            "docs/release-notes/v1.0.0.md": "Publish the fixture.\n",
        },
    )
    return public, old_private, repo.git("rev-parse", "dev")


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "disjoint"])
def test_builder_release_passes_candidate_main_and_annotated_tag(repo: Repo, shared: bool) -> None:
    public, _, private = release_graph(repo, shared)
    receiver = installed_hook(repo)
    repo.git("config", "remote.published.url", "fixture-push-alias")
    repo.git("config", f"url.{GITHUB_URL}.pushInsteadOf", "fixture-push-alias")
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("push", "--no-verify", "published", "github-main:main")
    result = repo.run("github_snapshot.sh", "--source", "dev", "--no-extensions")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    assert repo.git("rev-parse", "github-main^") == public
    assert "notes/maintainer-log.md" not in repo.files(tip)
    record_gate(repo, tip)
    repo.git("tag", "-am", "Fixture release", "v1.0.0", "github-main")
    refusals = []
    for spec in ("github-main:snapshot/v1.0.0", "github-main:main", "refs/tags/v1.0.0"):
        result = git_push(repo, "published", spec)
        if result.returncode != 0:
            refusals.append(result.stderr)
    assert not refusals, refusals
    assert repo.git(
        "--git-dir", str(receiver), "rev-parse", "main", "snapshot/v1.0.0", "v1.0.0^{}"
    ) == (f"{tip}\n{tip}\n{tip}")
    assert private not in remote_refs(receiver, repo)


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "disjoint"])
@pytest.mark.parametrize("stale", [False, True], ids=["current-dev", "stale-dev"])
def test_private_commit_refused_under_the_snapshot_source(
    repo: Repo, shared: bool, stale: bool
) -> None:
    _, old_private, private = release_graph(repo, shared)
    receiver = installed_hook(repo)
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("push", "--no-verify", "published", "github-main:main")
    before = remote_refs(receiver, repo)
    repo.git("branch", "private-topic", private)
    repo.git("switch", "--detach")
    if stale:
        repo.git("update-ref", "refs/heads/dev", old_private)
        repo.git("update-ref", "-d", "refs/remotes/published/main")
    repo.git("update-ref", "refs/heads/github-main", private)
    record_gate(repo, private)
    spec = "github-main:main" if shared and stale else "github-main:snapshot/v1.0.0"
    result = git_push(repo, "published", spec)
    assert result.returncode != 0 and "new private commit" in result.stderr
    witness = "refs/heads/private-topic" if stale and shared else "refs/heads/dev"
    # Named only in the owner-only diagnostic file (two hook copies may each write one).
    assert witness not in result.stdout + result.stderr
    assert witness in repo.diagnostics(result)
    assert remote_refs(receiver, repo) == before
