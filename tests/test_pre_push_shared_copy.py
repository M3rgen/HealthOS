"""The shared pre-push copy that `make hooks` registers for every worktree of a clone.

GitHub is served by a local bare repository through a fake ssh (`installed_hook`), private
mirrors are `file://` repositories: no test reaches the network.
"""

import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest
from support.snapshot_receipts import record_snapshot
from test_branch_scripts import Repo
from test_github_publication import (
    CONFIGURED_HOOKS,
    REQUIRE_CONFIGURED_HOOKS,
    SCANNER,
    configured_hooks,
    git_push,
    git_shim,
    installed_hook,
    push,
    record_gate,
    remote_refs,
    scanner,
    seed_disjoint_snapshot,
)
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo

ROOT = Path(__file__).resolve().parents[1]
HOOK = "scripts/hooks/pre-push"
SOURCE = "refs/remotes/private/dev"
# The hook before 3 December 2026 returned at once unless the remote was called `origin`.
OLD_HOOK = (
    "#!/usr/bin/env bash\n"
    '[ "${1:-}" = origin ] || exit 0\n'
    'echo "pre-push: old origin rules" >&2\n'
    "exit 1\n"
)
OLD_MAKEFILE = "hooks:\n\tgit config --local core.hooksPath scripts/hooks\n"
PRIVATE_ATTEMPT = "eklenti/x:refs/heads/other"
NEWER = "pre-push: newer fixture revision"
# Mirrors HEALTHOS_REQUIRE_CONFIGURED_HOOKS: set where the real scanner must be present.
REQUIRE_GITLEAKS = os.environ.get("HEALTHOS_REQUIRE_GITLEAKS") == "1"
real_gitleaks = pytest.mark.skipif(
    SCANNER is None and not REQUIRE_GITLEAKS,
    reason="needs the real gitleaks; HEALTHOS_REQUIRE_GITLEAKS=1 turns this skip into a failure",
)


def make_hooks(tree: Repo) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", "-s", "hooks"],
        cwd=tree.path,
        env=tree.env,
        capture_output=True,
        text=True,
        check=False,
    )


def checkout(repo: Repo, name: str, files: dict[str, str]) -> Repo:
    """A second worktree of the clone on a new branch from main, with `files` committed."""
    tree = Repo(repo.path.parent / name, Path(repo.env["HOME"]))
    tree.env = repo.env
    repo.git("worktree", "add", "-q", "-b", name, str(tree.path), "main")
    for path, text in files.items():
        tree.write(path, text)
    (tree.path / HOOK).chmod(0o755)
    tree.commit(f"{name} fixture", files)
    return tree


def old_checkout(repo: Repo) -> Repo:
    """A worktree at an ancestor of main whose hook still judged only the remote's name."""
    old = checkout(repo, "old-checkout", {HOOK: OLD_HOOK, "Makefile": OLD_MAKEFILE})
    current = repo.git("commit-tree", "main^{tree}", "-p", "old-checkout", "-m", "Current hook")
    repo.git("update-ref", "refs/heads/main", current)
    return old


def lane_checkout(repo: Repo) -> Repo:
    """An unmerged lane on top of main whose hook announces itself."""
    hook = (repo.path / HOOK).read_text(encoding="utf-8")
    # Descriptor 9 is the hook's own line to the terminal (its other output is captured).
    newer = hook.replace("unset TMOUT\n", f"unset TMOUT\necho '{NEWER}' >&9\n", 1)
    assert NEWER in newer
    lane = checkout(repo, "lane-checkout", {HOOK: newer})
    lane.write("Makefile", (ROOT / "Makefile").read_text(encoding="utf-8"))
    return lane


def store(repo: Repo) -> Path:
    common = repo.git("rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common) / "healthos-hooks"


def shared(repo: Repo) -> Path:
    """The installed version directory the pointer names."""
    return store(repo) / (store(repo) / "current").read_text().strip()


def private_mirror(repo: Repo) -> Path:
    mirror = repo.path.parent / "mirror.git"
    repo.git("init", "-q", "--bare", str(mirror))
    repo.git("remote", "add", "mirror", mirror.as_uri())
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", mirror.as_uri())
    return mirror


def recording_scanner(repo: Repo) -> Path:
    """Gitleaks stand-in that logs one line per invocation, and where it ran to scanner-places."""
    calls = Path(repo.env["HOME"]) / "scanner-calls"
    scanner(repo).write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/scanner-calls"\n'
        'printf "%s|%s\\n" "$(pwd -P)" "${GIT_DIR:-}" >> "$HOME/scanner-places"\n'
        'if [ "$1" = stdin ]; then cat >/dev/null; fi\n'
    )
    return calls


def policy(directory: Path) -> str:
    return f"--config {directory}/gitleaks.toml --gitleaks-ignore-path {directory}/gitleaksignore"


@pytest.fixture
def clone(repo: Repo) -> tuple[Repo, Repo, Path]:
    """The maintainer clone with an old worktree, after a first `make hooks` from main."""
    public = installed_hook(repo)
    seed_disjoint_snapshot(repo)
    old = old_checkout(repo)
    repo.write("Makefile", (ROOT / "Makefile").read_text(encoding="utf-8"))
    result = make_hooks(repo)
    assert result.returncode == 0, result.stderr
    return repo, old, public


@configured_hooks
@pytest.mark.parametrize(
    "target", ["published", "ssh://git@github.com/owner/project.git"], ids=["named", "address"]
)
def test_old_worktree_push_to_github_meets_the_current_rules(
    clone: tuple[Repo, Repo, Path], target: str
) -> None:
    repo, old, public = clone
    refused = git_push(old, target, PRIVATE_ATTEMPT)
    assert refused.returncode != 0 and "new private commit" in refused.stderr
    assert remote_refs(public, repo) == ""
    missing = git_push(old, target, "github-main:refs/heads/main")
    assert missing.returncode != 0 and "no CI gate receipt" in missing.stderr
    record_gate(repo, repo.git("rev-parse", "github-main"))
    record_snapshot(repo, repo.git("rev-parse", "github-main"))
    allowed = git_push(old, target, "github-main:refs/heads/main")
    assert allowed.returncode == 0, allowed.stderr
    assert repo.git("rev-parse", "github-main") in remote_refs(public, repo)


@configured_hooks
def test_private_pushes_work_from_old_and_current_worktrees(
    clone: tuple[Repo, Repo, Path],
) -> None:
    repo, old, _ = clone
    mirror = private_mirror(repo)
    for tree, branch in ((repo, "eklenti/x"), (old, "old-checkout")):
        result = git_push(tree, "mirror", branch)
        assert result.returncode == 0, result.stderr
        assert tree.git("rev-parse", branch) in remote_refs(mirror, repo)
    unlisted = repo.path.parent / "unlisted.git"
    repo.git("init", "-q", "--bare", str(unlisted))
    result = git_push(old, unlisted.as_uri(), "old-checkout")
    assert result.returncode != 0 and "unknown push target" in result.stderr
    assert remote_refs(unlisted, repo) == ""


@configured_hooks
def test_current_worktree_is_checked_by_the_shared_copy_and_its_own_hook(
    clone: tuple[Repo, Repo, Path],
) -> None:
    """Finding 2: the shared copy never steps aside, even for an identical checked-out hook."""
    repo, _, public = clone
    calls = recording_scanner(repo)
    assert (shared(repo) / "pre-push").read_bytes() == (repo.path / HOOK).read_bytes()
    refused = git_push(repo, "published", PRIVATE_ATTEMPT)
    assert refused.returncode != 0 and refused.stderr.count("new private commit") == 2
    record_gate(repo, repo.git("rev-parse", "github-main"))
    record_snapshot(repo, repo.git("rev-parse", "github-main"))
    allowed = git_push(repo, "published", "github-main:refs/heads/main")
    assert allowed.returncode == 0, allowed.stderr
    assert repo.git("rev-parse", "github-main") in remote_refs(public, repo)
    scans = [line for line in calls.read_text().splitlines() if "--log-opts=" in line]
    assert len(scans) == 2
    assert sum(policy(shared(repo)) in line for line in scans) == 1
    assert sum("--config" in line for line in scans) == 1


@configured_hooks
@pytest.mark.parametrize("change", ["hooks-path", "not-executable", "edited"])
def test_shared_copy_enforces_whatever_git_runs_next(
    clone: tuple[Repo, Repo, Path], change: str
) -> None:
    repo, _, public = clone
    options: list[str] = []
    if change == "hooks-path":
        empty = repo.path.parent / "no-hooks"
        empty.mkdir()
        options = ["-c", f"core.hooksPath={empty}"]
    elif change == "not-executable":
        (repo.path / HOOK).chmod(0o644)
    else:
        (repo.path / HOOK).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    result = subprocess.run(
        ["git", *options, "push", "published", PRIVATE_ATTEMPT],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "new private commit" in result.stderr
    assert remote_refs(public, repo) == ""


def git_input(repo: Repo, text: str, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo.path,
        env=repo.env,
        input=text,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@configured_hooks
def test_shared_scans_use_the_installed_scanner_policy(clone: tuple[Repo, Repo, Path]) -> None:
    """Finding 4: history and annotation scans of the shared copy name the installed files."""
    repo, old, public = clone
    calls = recording_scanner(repo)
    blob = git_input(repo, '[project]\nversion = "1.0.0"\n', "hash-object", "-w", "--stdin")
    tree = git_input(repo, f"100644 blob {blob}\tpyproject.toml\n", "mktree")
    tip = repo.git("commit-tree", tree, "-p", "github-main", "-m", "Release fixture")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_gate(repo, tip)
    record_snapshot(repo, tip)
    repo.git("tag", "-a", "-m", "Fixture release", "v1.0.0", tip)
    result = git_push(old, "published", "refs/tags/v1.0.0")
    assert result.returncode == 0, result.stderr
    assert "v1.0.0" in remote_refs(public, repo)
    lines = calls.read_text().splitlines()
    installed = policy(shared(repo))
    assert f"git {installed} --log-opts={tip} --redact --no-banner" in lines
    assert f"stdin {installed} --redact --no-banner" in lines
    assert all(installed in line for line in lines), lines
    places = (Path(repo.env["HOME"]) / "scanner-places").read_text().splitlines()
    git_dir = old.git("rev-parse", "--absolute-git-dir")
    assert set(places) == {f"{shared(repo).resolve()}|{git_dir}"}, places
    assert (shared(repo) / "gitleaks.toml").read_text() == "[extend]\nuseDefault = true\n"
    assert (shared(repo) / "gitleaksignore").read_text() == ""


@configured_hooks
def test_moved_clone_keeps_its_shared_copy(clone: tuple[Repo, Repo, Path]) -> None:
    """Finding 5: the command resolves the common Git directory when Git runs it."""
    repo, _, _ = clone
    mirror = private_mirror(repo)
    command = repo.git("config", "--get", "hook.healthos-guard.command")
    assert str(repo.path) not in command
    moved = Repo(repo.path.parent / "moved clone ş İ", Path(repo.env["HOME"]))
    moved.env = repo.env
    repo.path.rename(moved.path)
    result = git_push(moved, "mirror", "eklenti/x")
    assert result.returncode == 0, result.stderr
    assert moved.git("rev-parse", "eklenti/x") in remote_refs(mirror, moved)
    refused = git_push(moved, "published", PRIVATE_ATTEMPT)
    assert refused.returncode != 0 and refused.stderr.count("new private commit") == 2


@configured_hooks
def test_remote_named_like_the_shared_marker_reaches_a_listed_receiver(
    clone: tuple[Repo, Repo, Path],
) -> None:
    """Finding 6: only three arguments with the marker first select the shared mode."""
    repo, _, _ = clone
    mirror = repo.path.parent / "marker.git"
    repo.git("init", "-q", "--bare", str(mirror))
    repo.git("remote", "add", "--", "--shared", mirror.as_uri())
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", mirror.as_uri())
    result = git_push(repo, "--", "--shared", "eklenti/x")
    assert result.returncode == 0, result.stderr
    assert repo.git("rev-parse", "eklenti/x") in remote_refs(mirror, repo)
    oid = repo.git("rev-parse", "eklenti/x")
    direct = push(
        repo, f"refs/heads/eklenti/x {oid} refs/heads/y {'0' * 40}\n", "--shared", mirror.as_uri()
    )
    assert direct.returncode == 0, direct.stderr


@configured_hooks
def test_old_checkouts_make_hooks_leaves_the_shared_copy(
    clone: tuple[Repo, Repo, Path],
) -> None:
    repo, old, public = clone
    result = make_hooks(old)
    assert result.returncode == 0, result.stderr
    refused = git_push(old, "published", PRIVATE_ATTEMPT)
    assert refused.returncode != 0 and "new private commit" in refused.stderr
    assert remote_refs(public, repo) == ""


@configured_hooks
def test_an_unmerged_lane_cannot_replace_the_shared_copy(clone: tuple[Repo, Repo, Path]) -> None:
    """Finding 1: the copy comes from the designated source commit, never from a checkout."""
    repo, old, _ = clone
    private_mirror(repo)
    installed = shared(repo)
    result = make_hooks(repo)
    assert result.returncode != 0 and "healthos.hookSource" in result.stderr
    repo.git("update-ref", SOURCE, "main")
    repo.git("config", "--local", "healthos.hookSource", SOURCE)
    lane = lane_checkout(repo)
    hint = git_push(lane, "mirror", "lane-checkout")
    assert hint.returncode == 0, hint.stderr
    assert "make hooks installs it from the reviewed commit" in hint.stderr
    assert "run make hooks here" not in hint.stderr
    result = make_hooks(lane)
    assert result.returncode != 0 and "an older Makefile cannot know" in result.stderr
    assert shared(repo) == installed
    assert (installed / "pre-push").read_bytes() == subprocess.run(
        ["git", "show", f"main:{HOOK}"],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        check=True,
    ).stdout
    assert NEWER not in git_push(old, "mirror", "old-checkout").stderr

    repo.git("update-ref", SOURCE, "lane-checkout")  # merged: the source worktree is now there
    result = make_hooks(lane)
    assert result.returncode == 0, result.stderr
    assert (shared(repo) / "revision").read_text() == f"{lane.git('rev-parse', 'HEAD')}\n"
    assert NEWER in git_push(old, "mirror", "old-checkout:refs/heads/again").stderr

    current = shared(repo)
    repo.git("update-ref", SOURCE, "main")
    result = make_hooks(repo)
    assert result.returncode != 0 and "does not contain the installed revision" in result.stderr
    assert shared(repo) == current


@configured_hooks
def test_first_install_reads_the_committed_hook(repo: Repo) -> None:
    installed_hook(repo)
    repo.write("Makefile", (ROOT / "Makefile").read_text(encoding="utf-8"))
    committed = repo.git("cat-file", "blob", f"HEAD:{HOOK}")
    (repo.path / HOOK).write_text(committed + "\n# uncommitted edit\n", encoding="utf-8")
    result = make_hooks(repo)
    assert result.returncode == 0, result.stderr
    assert (shared(repo) / "pre-push").read_text() == committed + "\n"
    assert (shared(repo) / "revision").read_text() == f"{repo.git('rev-parse', 'HEAD')}\n"
    assert (shared(repo) / "pre-push").stat().st_mode & 0o111


@configured_hooks
def test_identical_reinstall_keeps_the_recorded_revision(clone: tuple[Repo, Repo, Path]) -> None:
    """A snapshot root with the same files must not move the revision a later update needs."""
    repo, _, _ = clone
    installed = shared(repo)
    revision = (installed / "revision").read_text()
    snapshot = repo.git("commit-tree", "main^{tree}", "-m", "Unrelated snapshot root")
    repo.git("update-ref", SOURCE, snapshot)
    repo.git("config", "--local", "healthos.hookSource", SOURCE)
    root = Repo(repo.path.parent / "snapshot-root", Path(repo.env["HOME"]))
    root.env = repo.env
    repo.git("worktree", "add", "-q", "--detach", str(root.path), snapshot)
    root.write("Makefile", (ROOT / "Makefile").read_text(encoding="utf-8"))
    result = make_hooks(root)
    assert result.returncode == 0, result.stderr
    assert shared(repo) == installed and (installed / "revision").read_text() == revision
    assert len(list(store(repo).glob("version.*"))) == 1
    lane = lane_checkout(repo)
    repo.git("update-ref", SOURCE, lane.git("rev-parse", "HEAD"))
    result = make_hooks(lane)
    assert result.returncode == 0, result.stderr
    assert NEWER in (shared(repo) / "pre-push").read_text()


@configured_hooks
def test_installers_are_serialized_and_publish_one_pointer(
    clone: tuple[Repo, Repo, Path],
) -> None:
    repo, _, _ = clone
    installed = shared(repo)
    assert sorted(path.name for path in installed.iterdir()) == [
        "github_snapshot_receipt.py",
        "gitleaks.toml",
        "gitleaksignore",
        "pre-push",
        "revision",
    ]
    (store(repo) / "lock").mkdir()
    lane = lane_checkout(repo)
    repo.git("update-ref", SOURCE, lane.git("rev-parse", "HEAD"))
    repo.git("config", "--local", "healthos.hookSource", SOURCE)
    result = make_hooks(lane)
    assert result.returncode != 0 and "lock exists" in result.stderr
    assert shared(repo) == installed
    (store(repo) / "lock").rmdir()
    result = make_hooks(lane)
    assert result.returncode == 0, result.stderr
    assert shared(repo) != installed and not (store(repo) / "lock").exists()
    assert not (store(repo) / "current.new").exists()


@configured_hooks
def test_disabled_registration_is_not_reported_as_an_old_git(
    clone: tuple[Repo, Repo, Path],
) -> None:
    repo, _, _ = clone
    repo.git("config", "--local", "hook.healthos-guard.enabled", "false")
    repo.git("config", "--local", "healthos.hookSource", "main")
    result = make_hooks(repo)
    assert result.returncode != 0 and "hook.healthos-guard.enabled is false" in result.stderr
    assert "2.54" not in result.stderr


def test_make_hooks_refuses_a_git_without_configured_hooks(repo: Repo) -> None:
    """Unconditional: the shim answers `git hook` as a Git before 2.54 does."""
    repo.write("Makefile", (ROOT / "Makefile").read_text(encoding="utf-8"))
    git_shim(repo, 'if [ "$1" = hook ] || [ "$3" = hook ] || [ "$5" = hook ]; then exit 129; fi')
    result = make_hooks(repo)
    assert result.returncode != 0 and "cannot run configured hooks" in result.stderr
    assert not store(repo).exists()
    assert (
        subprocess.run(
            ["git", "config", "--get-regexp", "^(core\\.hookspath|hook\\.)"],
            cwd=repo.path,
            env=repo.env,
            capture_output=True,
            check=False,
        ).stdout
        == b""
    )


def test_configured_hooks_are_present_where_required() -> None:
    if not REQUIRE_CONFIGURED_HOOKS:
        pytest.skip("HEALTHOS_REQUIRE_CONFIGURED_HOOKS is not set")
    assert CONFIGURED_HOOKS, (
        "HEALTHOS_REQUIRE_CONFIGURED_HOOKS=1, but this Git cannot run configured hooks "
        "(needs 2.54 or later), so the shared pre-push copy is untested"
    )


@pytest.mark.parametrize("setup", ["never", "hooks-path-only"])
def test_clone_without_the_shared_copy_behaves_as_documented(repo: Repo, setup: str) -> None:
    """Without `make hooks` no HealthOS hook runs; with only core.hooksPath each checkout's own."""
    public = installed_hook(repo)
    seed_disjoint_snapshot(repo)
    old = old_checkout(repo)
    if setup == "never":
        repo.git("config", "--unset", "core.hooksPath")
    current = git_push(repo, "published", PRIVATE_ATTEMPT)
    if setup == "never":
        assert current.returncode == 0, current.stderr
    else:
        assert current.returncode != 0 and "new private commit" in current.stderr
    result = git_push(old, "published", "old-checkout:refs/heads/old")
    assert result.returncode == 0, result.stderr
    assert old.git("rev-parse", "old-checkout") in remote_refs(public, repo)


def valid_pointer(repo: Repo) -> bool:
    name = (store(repo) / "current").read_text().strip()
    hook = store(repo) / name / "pre-push"
    return name.startswith("version.") and hook.is_file() and os.access(hook, os.X_OK)


def recovery_commands() -> str:
    recovery = (ROOT / "docs/DEVELOPMENT.md").read_text().split("- **Recovery.**", 1)[1]
    return dedent(recovery.split("```sh\n", 1)[1].split("```", 1)[0])


def recover_shared_hook(repo: Repo, old: Repo, mirror: Path) -> None:
    # Observe the gap after cleanup by wrapping make, while running the guide's commands verbatim.
    observe = """
make() {
  result=$(git -C "$RECOVERY_OLD" push mirror eklenti/x:refs/heads/during-repair 2>&1) && {
    printf 'mid-repair push unexpectedly succeeded:\\n%s\\n' "$result" >&2
    return 1
  }
  printf '%s\\n' "$result" >&2
  printf '%s\\n' "$result" | grep -q 'the shared hook is being repaired' || return 1
  command make "$@"
}
"""
    result = subprocess.run(
        ["sh", "-c", observe + recovery_commands()],
        cwd=repo.path,
        env={**repo.env, "RECOVERY_OLD": str(old.path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "the shared hook is being repaired" in result.stderr
    assert "refs/heads/during-repair" not in remote_refs(mirror, repo)
    assert valid_pointer(repo)
    assert repo.git("hook", "list", "pre-push").splitlines() == [
        "healthos-guard",
        "hook from hookdir",
    ]
    result = git_push(old, "mirror", "eklenti/x:refs/heads/after-repair")
    assert result.returncode == 0, result.stderr
    assert f"{repo.git('rev-parse', 'eklenti/x')} commit\trefs/heads/after-repair" in remote_refs(
        mirror, repo
    )


@configured_hooks
@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "empty",
        "dangling",
        "two-lines",
        "not-executable",
        "store-removed",
        "flat-file",
        "store-only",
    ],
)
def test_a_broken_pointer_refuses_the_push_and_the_bootstrap(
    clone: tuple[Repo, Repo, Path], damage: str
) -> None:
    """B1: a push never runs another file, and the installer never mistakes it for a new clone."""
    repo, old, _ = clone
    mirror = private_mirror(repo)
    flat = store(repo) / "pre-push"
    ran = Path(repo.env["HOME"]) / "flat-ran"
    if damage == "flat-file":
        flat.write_text(f"#!/bin/sh\ntouch '{ran}'\nexit 0\n")
        flat.chmod(0o755)
        (store(repo) / "current").unlink()
    elif damage in ("missing", "store-only"):
        (store(repo) / "current").unlink()
    elif damage == "empty":
        (store(repo) / "current").write_text("")
    elif damage == "dangling":
        (store(repo) / "current").write_text("version.gone\n")
    elif damage == "two-lines":
        name = (store(repo) / "current").read_text().strip()
        (store(repo) / "current").write_text(f"{name}\n{name}\n")
    elif damage == "not-executable":
        (shared(repo) / "pre-push").chmod(0o644)
    else:
        aside = repo.path.parent / "store-aside"
        store(repo).rename(aside)
    result = git_push(repo, "mirror", "eklenti/x")
    assert result.returncode != 0
    assert f"shared hook installation in {store(repo)} has no valid current version" in (
        result.stderr
    )
    assert "docs/DEVELOPMENT.md" in result.stderr
    assert remote_refs(mirror, repo) == "" and not ran.exists()
    repo.git("update-ref", SOURCE, "main")
    for key in (None, SOURCE):
        if key:
            repo.git("config", "--local", "healthos.hookSource", key)
        result = make_hooks(repo)
        assert result.returncode != 0 and "inconsistent" in result.stderr, result.stderr
        assert "--remove-section hook.healthos-guard" in result.stderr
    if damage == "store-only":
        repo.git("config", "--local", "--remove-section", "hook.healthos-guard")
    recover_shared_hook(repo, old, mirror)
    assert recovery_commands().rstrip() in result.stderr
    assert git_push(repo, "mirror", "eklenti/x").returncode == 0


@configured_hooks
def test_a_flat_leftover_beside_a_valid_pointer_is_inconsistent(
    clone: tuple[Repo, Repo, Path],
) -> None:
    repo, _, _ = clone
    mirror = private_mirror(repo)
    (store(repo) / "pre-push.revision").write_text("0" * 40 + "\n")
    assert git_push(repo, "mirror", "eklenti/x").returncode == 0
    assert repo.git("rev-parse", "eklenti/x") in remote_refs(mirror, repo)
    repo.git("config", "--local", "healthos.hookSource", "main")
    result = make_hooks(repo)
    assert result.returncode != 0 and "unexpected pre-push.revision" in result.stderr


@configured_hooks
@pytest.mark.parametrize("moment", ["before-rename", "after-rename"])
def test_an_interrupted_publication_never_leaves_a_dangling_pointer(
    clone: tuple[Repo, Repo, Path], moment: str
) -> None:
    """B2: TERM right before or right after the pointer rename keeps every pointer's target."""
    repo, _, _ = clone
    private_mirror(repo)
    installed = shared(repo)
    lane = lane_checkout(repo)
    repo.git("update-ref", SOURCE, lane.git("rev-parse", "HEAD"))
    repo.git("config", "--local", "healthos.hookSource", SOURCE)
    shim = scanner(repo).with_name("mv")
    real_rename = '/bin/mv "$@" || exit\n'
    if moment == "after-rename":
        body = real_rename + 'case "$*" in *current.new*) kill -TERM "$PPID" ;; esac\n'
    else:  # the signal lands first, so the rename never happens
        body = 'case "$*" in *current.new*) kill -TERM "$PPID"; exit 1 ;; esac\n' + real_rename
    shim.write_text("#!/bin/sh\n" + body)
    shim.chmod(0o755)
    result = make_hooks(lane)
    shim.unlink()
    assert result.returncode != 0, result.stdout
    assert valid_pointer(repo) and not (store(repo) / "lock").exists()
    versions = sorted(store(repo).glob("version.*"))
    assert len(versions) == 2 and all((path / "revision").is_file() for path in versions)
    assert (shared(repo) == installed) is (moment == "before-rename")
    assert git_push(repo, "mirror", "eklenti/x").returncode == 0
    result = make_hooks(lane)
    assert result.returncode == 0, result.stderr
    assert NEWER in (shared(repo) / "pre-push").read_text()


@configured_hooks
def test_make_hooks_refuses_a_worktree_that_is_not_the_source(
    clone: tuple[Repo, Repo, Path],
) -> None:
    """B4: an installer run from another checkout cannot change the shared copy."""
    repo, old, _ = clone
    installed = shared(repo)
    repo.git("update-ref", SOURCE, "main")
    repo.git("config", "--local", "healthos.hookSource", SOURCE)
    repo.git("config", "--local", "--unset", "core.hooksPath")
    result = make_hooks(lane_checkout(repo))
    assert result.returncode != 0 and "an older Makefile cannot know" in result.stderr
    assert repo.git("config", "--local", "core.hooksPath") == "scripts/hooks"
    assert shared(repo) == installed
    assert make_hooks(repo).returncode == 0
    assert make_hooks(old).returncode == 0  # the earlier one-line installer: core.hooksPath only
    assert shared(repo) == installed


def scan_report(tree: Repo, *args: str, text: str | None = None) -> str:
    """The fingerprint the real scanner gives the synthetic finding."""
    report = Path(tree.env["HOME"]) / "report.json"
    subprocess.run(
        [str(SCANNER), *args, "--report-format", "json", "--report-path", str(report)]
        + ["--exit-code", "0", "--no-banner", "--log-level", "error"],
        cwd=tree.path,
        env=tree.env,
        input=text,
        capture_output=True,
        text=True,
        check=True,
    )
    findings = json.loads(report.read_text())
    assert len(findings) == 1, findings
    return findings[0]["Fingerprint"]


@configured_hooks
@pytest.mark.parametrize("variable", ["GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"])
def test_shared_refuses_relative_object_paths_before_scanning(
    clone: tuple[Repo, Repo, Path], variable: str
) -> None:
    repo, old, public = clone
    calls = recording_scanner(repo)
    tip = repo.git("rev-parse", "github-main")
    record_gate(repo, tip)
    objects = Path(repo.git("rev-parse", "--path-format=absolute", "--git-path", "objects"))
    relative = os.path.relpath(objects, old.path)
    value = relative if variable == "GIT_OBJECT_DIRECTORY" else f'{objects}:"{relative}"'
    old.env = {**old.env, variable: value}
    result = git_push(old, "published", "github-main:refs/heads/main")
    assert result.returncode != 0, result
    assert variable in result.stderr and "absolute paths are required" in result.stderr
    assert not calls.exists() and remote_refs(public, repo) == ""


@configured_hooks
@real_gitleaks
def test_shared_scans_objects_in_absolute_alternates(clone: tuple[Repo, Repo, Path]) -> None:
    assert SCANNER, "HEALTHOS_REQUIRE_GITLEAKS=1, but gitleaks is not installed"
    repo, old, public = clone
    scanner(repo).unlink()
    scanner(repo).symlink_to(SCANNER)
    token = "gh" + "p_" + "aB3dE6gH9jK2mN5pQ8sT1vW4xY7zC0fD2gH5"
    leak = git_input(repo, f"value = {token}\n", "hash-object", "-w", "--stdin")
    tree = git_input(repo, f"100644 blob {leak}\tfixture.txt\n", "mktree")
    tip = repo.git("commit-tree", tree, "-p", "github-main", "-m", "Alternate fixture")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_gate(repo, tip)
    path = f"{tip[:2]}/{tip[2:]}"
    alternate = repo.path.parent / "external:objects"
    (alternate / tip[:2]).mkdir(parents=True)
    objects = Path(repo.git("rev-parse", "--path-format=absolute", "--git-path", "objects"))
    (objects / path).rename(alternate / path)
    with pytest.raises(subprocess.CalledProcessError):
        old.git("cat-file", "-e", tip)
    spec = "github-main:refs/heads/main"
    variable = "GIT_ALTERNATE_OBJECT_DIRECTORIES"
    old.env = {**old.env, variable: f'"{os.path.relpath(alternate, old.path)}"'}
    assert old.git("cat-file", "-t", tip) == "commit"
    result = git_push(old, "published", spec)
    assert result.returncode != 0, result
    assert variable in result.stderr and "absolute paths are required" in result.stderr
    assert remote_refs(public, repo) == ""

    old.env[variable] = f'{objects}:"\\057{str(alternate)[1:]}"'
    assert old.git("cat-file", "-t", tip) == "commit"
    result = git_push(old, "published", spec)
    assert result.returncode != 0 and "gitleaks rejected the push" in result.stderr, result.stderr
    assert "leaks found: 1" in old.diagnostics(result)
    assert "leaks found" not in result.stdout + result.stderr
    assert token not in result.stdout + result.stderr and remote_refs(public, repo) == ""


@configured_hooks
@real_gitleaks
@pytest.mark.parametrize("mode", ["history", "annotation"])
def test_shared_scans_ignore_the_pushing_checkouts_ignore_file(
    clone: tuple[Repo, Repo, Path], mode: str
) -> None:
    """B3: a .gitleaksignore in the pushing checkout cannot hide a finding from the shared copy."""
    assert SCANNER, "HEALTHOS_REQUIRE_GITLEAKS=1, but gitleaks is not installed"
    repo, old, public = clone
    scanner(repo).unlink()
    scanner(repo).symlink_to(SCANNER)
    # Invented and nonfunctional; assembled at runtime so this test is safe to publish.
    token = "gh" + "p_" + "aB3dE6gH9jK2mN5pQ8sT1vW4xY7zC0fD2gH5"
    files = '[project]\nversion = "1.0.0"\n'
    blob = git_input(repo, files, "hash-object", "-w", "--stdin")
    entries = f"100644 blob {blob}\tpyproject.toml\n"
    if mode == "history":
        leak = git_input(repo, f"value = {token}\n", "hash-object", "-w", "--stdin")
        entries += f"100644 blob {leak}\tfixture.txt\n"
    tree = git_input(repo, entries, "mktree")
    tip = repo.git("commit-tree", tree, "-p", "github-main", "-m", "Release fixture")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_gate(repo, tip)
    if mode == "history":
        fingerprint = scan_report(old, "git", f"--log-opts={tip}")
        spec, reason = "github-main:refs/heads/main", "gitleaks rejected the push"
    else:
        repo.git("tag", "-a", "-m", f"Fixture release\n\nvalue = {token}", "v1.0.0", tip)
        annotation = repo.git("cat-file", "-p", "v1.0.0") + "\n"
        fingerprint = scan_report(old, "stdin", text=annotation)
        spec, reason = "refs/tags/v1.0.0", "cannot read or scan the annotation"
    old.write(".gitleaksignore", f"{fingerprint}\n")
    if mode == "history":
        # The checkout's ignore file does suppress the finding where the checkout is scanned.
        checked = subprocess.run(
            [str(SCANNER), "git", f"--log-opts={tip}", "--exit-code", "1", "--no-banner"],
            cwd=old.path,
            env=old.env,
            capture_output=True,
            check=False,
        )
    else:
        checked = subprocess.run(
            [str(SCANNER), "stdin", "--exit-code", "1", "--no-banner"],
            cwd=old.path,
            env=old.env,
            input=annotation.encode(),
            capture_output=True,
            check=False,
        )
    assert checked.returncode == 0, checked.stderr
    result = git_push(old, "published", spec)
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert token not in result.stdout + result.stderr
    assert remote_refs(public, repo) == ""


def test_gitleaks_is_present_where_required() -> None:
    if not REQUIRE_GITLEAKS:
        pytest.skip("HEALTHOS_REQUIRE_GITLEAKS is not set")
    assert SCANNER, "HEALTHOS_REQUIRE_GITLEAKS=1, but gitleaks is not installed"
