"""Public snapshot gates and the installed push hook in isolated repositories."""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import test_branch_scripts
from support.refusals import refused
from support.snapshot_receipts import record_snapshot, refused_without_receipt
from test_branch_scripts import RELEASE, Repo

SCANNER = shutil.which("gitleaks")
PRIVATE_URL = "file:///srv/private-mirror/project.git"
GITHUB_URL = "git@github.com:owner/project.git"
ZERO = "0" * 40
# Spellings git may report for a GitHub push; credentials are assembled so no scanner flags them.
GITHUB_URLS = [
    "https://github.com/owner/project.git",
    "https://github.com/owner/project",
    "git@github.com:owner/project.git",
    "github.com:owner/project.git",
    "ssh://git@github.com/owner/project.git",
    "ssh://git@github.com:22/owner/project",
    "git+ssh://git@github.com/owner/project.git",
    "ssh://git@ssh.github.com:443/owner/project.git",
    "HTTPS://GitHub.COM/Owner/Project.GIT",
    "git@GITHUB.com:owner/project",
    "https://www.github.com/owner/project.git",
    "https://user" + "@github.com/owner/project.git",
    "https://user:" + "placeholder" + "@github.com/owner/project.git",
    "https://github.com:443/owner/project.git",
    "http://github.com/owner/project",
    "https://github.com./owner/project.git",
    "https://github%2Ecom/owner/project.git",
]
UNKNOWN_URLS = [
    "file:///srv/other-mirror/project.git",
    "/srv/other-mirror/project.git",
    "https://code.example.invalid/owner/project.git",
    "git@code.example.invalid:owner/project.git",
    "https://github.com.example.invalid/owner/project.git",
    "https://example.invalid/github.com/owner/project.git",
    "https://github.com" + "@example.invalid/owner/project.git",
    "",
]


branch_repo = test_branch_scripts.repo


@pytest.fixture
def repo(branch_repo: Repo) -> Repo:
    branch_repo.git("remote", "add", "published", GITHUB_URL)
    receiver = branch_repo.path.parent / "advertised.git"
    branch_repo.git("init", "-q", "--bare", str(receiver))
    branch_repo.git("push", receiver.as_uri(), "main:main")
    branch_repo.env.update(
        FIXTURE_GIT=shutil.which("git") or "git",
        FIXTURE_LS_REMOTE=receiver.as_uri(),
        GIT_ALLOW_PROTOCOL="file",
    )
    git_shim(branch_repo)
    return branch_repo


def scanner(repo: Repo) -> Path:
    return Path(repo.env["HOME"]) / "bin/gitleaks"


def git_shim(repo: Repo, body: str = "") -> None:
    git = scanner(repo).with_name("git")
    git.write_text(
        f"#!/bin/sh\n{body}\n"
        'if [ "$1" = ls-remote ] && [ "$2" = -- ] && [ -n "${FIXTURE_LS_REMOTE:-}" ]; then\n'
        '  exec "$FIXTURE_GIT" ls-remote -- "$FIXTURE_LS_REMOTE"\n'
        "fi\n"
        'exec "$FIXTURE_GIT" "$@"\n'
    )
    git.chmod(0o755)


def push(
    repo: Repo,
    updates: str,
    remote: str = "public",
    url: str = GITHUB_URL,
    *,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the hook as git does: remote name (or address) and the address actually pushed to."""
    return subprocess.run(
        ["bash", "scripts/hooks/pre-push", remote, url],
        input=updates,
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def record_gate(repo: Repo, oid: str) -> None:
    """What a passing `make ci-gate` leaves behind: scripts/ci_gate.sh's per-commit receipt."""
    receipt = Path(repo.path / repo.git("rev-parse", "--git-common-dir"), "healthos-ci-gate", oid)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(f"tree {repo.git('rev-parse', f'{oid}^{{tree}}')}\n")


def test_dry_run_checks_publication_tree_and_keeps_index(repo: Repo) -> None:
    repo.write("CHANGELOG.md", "uncommitted text must not be used\n")
    repo.git("add", "CHANGELOG.md")
    before = repo.git("write-tree"), repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert RELEASE in result.stdout
    assert before == (repo.git("write-tree"), repo.git("rev-parse", "github-main"))
    args = (Path(repo.env["HOME"]) / "scanner-args").read_text().splitlines()
    assert args[0] == "dir"
    assert not Path(args[1]).exists()  # temporary tree removed after scanning
    assert "--redact" in args and "--allow-leaks" not in args
    result = repo.run("github_snapshot.sh", "--override", "docs/BRANCHES.md=main")
    assert result.returncode == 0, result.stderr
    assert "docs/BRANCHES.md" not in repo.files("github-main")


@pytest.mark.parametrize("location", ["content", "path", "binary"])
def test_dry_run_forbidden_patterns_are_literal_multiple_values(repo: Repo, location: str) -> None:
    marker = "private.host-fixture"
    repo.git(
        "config", "--local", "--add", "healthos.githubForbidPattern", marker.replace(".", r"\.")
    )
    path = f"notes/{marker.upper()}.txt" if location == "path" else "notes/public.txt"
    content = "public text" if location == "path" else marker.upper()
    repo.commit("fixture", {path: "\0" + content if location == "binary" else content})
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run", "--allow-references")
    assert result.returncode == 1
    assert "forbidden pattern" in result.stderr
    assert repo.git("rev-parse", "github-main") == before
    repo.commit("clean", {path: "privateXhost-fixture"})
    if location != "path":
        assert repo.run("github_snapshot.sh", "--dry-run").returncode == 0


def test_configured_private_markers_stop_dry_run(repo: Repo) -> None:
    markers = (
        "198.51.100.",
        "fixture-host",
        "fixture-forge",
        "Fixture-Session",
        "fixture-agent@example.invalid",
    )
    for marker in markers:
        repo.git("config", "--local", "--add", "healthos.githubForbidPattern", re.escape(marker))
    for marker in markers:
        repo.commit("private marker fixture", {"fixture.txt": marker})
        result = repo.run("github_snapshot.sh", "--dry-run")
        assert result.returncode == 1 and "forbidden pattern" in result.stderr


@pytest.mark.parametrize(
    "message", ["Update eklenti/private", "Release abc1234", "Fix " + "A2" * 32]
)
def test_dry_run_rejects_private_message_references(repo: Repo, message: str) -> None:
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run", "-m", message)
    assert result.returncode == 1
    assert "commit message" in result.stderr
    assert repo.git("rev-parse", "github-main") == before
    repo.commit("changelog fixture", {"CHANGELOG.md": f"## Release\n\n- {message}\n"})
    assert repo.run("github_snapshot.sh", "--dry-run").returncode == 1


def test_snapshot_requires_changelog_patterns_and_scanner(repo: Repo) -> None:
    repo.commit("changelog fixture", {"CHANGELOG.md": "# No version section\n"})
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 2 and "heading and bullet list" in result.stderr
    repo.git("config", "--unset-all", "healthos.githubForbidPattern")
    result = repo.run("github_snapshot.sh", "--dry-run", "-m", "Public release")
    assert result.returncode == 0, result.stderr
    repo.git("config", "healthos.githubForbidPattern", "[")
    result = repo.run("github_snapshot.sh", "--dry-run", "-m", "Public release")
    assert refused(result, "github_snapshot", "forbidden-pattern-invalid", status=2)
    repo.git("config", "healthos.githubForbidPattern", "private-fixture")
    # Keep the normal tools available while deliberately omitting gitleaks.
    bin_dir = scanner(repo).parent
    scanner(repo).unlink()
    for name in ("awk", "bash", "python3", "dirname", "mktemp", "rm", "head", "sed", "grep", "tr"):
        executable = shutil.which(name)
        assert executable
        (bin_dir / name).symlink_to(executable)
    repo.env["PATH"] = str(bin_dir)
    result = repo.run("github_snapshot.sh", "--dry-run", "-m", "Public release")
    assert result.returncode == 2 and "gitleaks is required" in result.stderr
    oid = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--detach")
    repo.git("update-ref", "refs/heads/main", "dev")
    result = push(repo, f"refs/heads/github-main {oid} refs/heads/main {'0' * 40}\n")
    assert result.returncode == 1 and "gitleaks is required" in result.stderr


@pytest.mark.parametrize("location", ["content", "path", "binary"])
@pytest.mark.parametrize(
    "marker",
    ["192" + ".168.", "homelab" + ".local"],
)
def test_default_patterns_reject_private_markers(repo: Repo, marker: str, location: str) -> None:
    repo.git("config", "--unset-all", "healthos.githubForbidPattern")
    path = f"notes/{marker.upper().lstrip('/')}.txt" if location == "path" else "notes/fixture.txt"
    content = "public fixture" if location == "path" else marker.upper()
    repo.commit("synthetic marker", {path: "\0" + content if location == "binary" else content})
    before = repo.git("rev-parse", "github-main"), repo.git("write-tree")
    result = repo.run("github_snapshot.sh", "--dry-run", "--allow-references")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "forbidden pattern" in result.stderr
    # The matching path may hold the marker itself: it goes to the diagnostic file only.
    assert path not in result.stdout + result.stderr and path in repo.diagnostics(result)
    assert content not in result.stdout + result.stderr
    assert before == (repo.git("rev-parse", "github-main"), repo.git("write-tree"))


def test_configured_patterns_replace_defaults_and_list_all_findings(repo: Repo) -> None:
    repo.commit("synthetic marker", {"fixture.txt": "codex-" + "bot"})
    assert repo.run("github_snapshot.sh", "--dry-run").returncode == 0
    repo.git("config", "--add", "healthos.githubForbidPattern", "second-private-fixture")
    repo.commit(
        "synthetic markers",
        {"one.txt": "PRIVATE-HOST-FIXTURE", "two.txt": "SECOND-PRIVATE-FIXTURE"},
    )
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert refused(result, "github_snapshot", "forbidden-pattern", status=1)
    assert "forbidden pattern in publication tree (content or path), 2 file(s)" in result.stderr
    assert "forbidden pattern 1 (content or path), files: 1" in repo.diagnostics(result)
    assert "forbidden pattern 2 (content or path), files: 1" in repo.diagnostics(result)
    assert "one.txt" in repo.diagnostics(result) and "two.txt" in repo.diagnostics(result)
    shown = result.stdout + result.stderr
    assert "one.txt" not in shown and "two.txt" not in shown
    assert "PRIVATE-HOST-FIXTURE" not in shown + repo.diagnostics(result)
    assert "SECOND-PRIVATE-FIXTURE" not in shown + repo.diagnostics(result)


def test_scanner_failure_cannot_be_bypassed_or_move_snapshot(repo: Repo) -> None:
    scanner(repo).write_text("#!/bin/sh\nexit 7\n")
    before = repo.git("rev-parse", "github-main")
    for arguments in (("--dry-run",), ("--allow-references",)):
        result = repo.run("github_snapshot.sh", *arguments)
        assert result.returncode == 1 and "gitleaks rejected" in result.stderr
    assert repo.git("rev-parse", "github-main") == before


@pytest.mark.skipif(SCANNER is None, reason="real gitleaks is required for secret detection")
def test_real_scanner_rejects_synthetic_key_even_with_archive_exclusion(repo: Repo) -> None:
    assert SCANNER
    scanner(repo).unlink()
    scanner(repo).symlink_to(SCANNER)
    clean = repo.run("github_snapshot.sh", "--dry-run")
    assert clean.returncode == 0, clean.stderr
    # Invented and nonfunctional; assemble at runtime so this test is safe to publish.
    token = "gh" + "p_" + "aB3dE6gH9jK2mN5pQ8sT1vW4xY7zC0fD2gH5"
    repo.commit(
        "synthetic credential fixture",
        {"fixture.txt": token, ".gitattributes": "fixture.txt export-ignore\n"},
    )
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "gitleaks rejected" in result.stderr
    assert "leaks found" in repo.diagnostics(result)  # scanner output goes to the diagnostic file
    assert token not in result.stdout + result.stderr + repo.diagnostics(result)
    assert repo.git("rev-parse", "github-main") == before
    new = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--detach")
    repo.git("update-ref", "refs/heads/main", before)
    record_gate(repo, new)
    result = push(repo, f"refs/heads/github-main {new} refs/heads/main {before}\n")
    assert result.returncode == 1 and "gitleaks rejected" in result.stderr
    assert token not in result.stdout + result.stderr


def test_hook_checks_every_ref_and_leaves_private_remote_alone(repo: Repo) -> None:
    old = repo.git("rev-parse", "main")
    new = repo.git("rev-parse", "eklenti/apple")
    good = f"refs/heads/github-main {new} refs/heads/main {old}\n"
    bad = f"refs/heads/eklenti/private {new} refs/heads/other {old}\n"
    assert push(repo, good + bad).returncode == 1
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    assert push(repo, bad, "private-mirror", PRIVATE_URL).returncode == 0
    assert push(repo, good.replace("refs/heads/main", "refs/tags/release")).returncode == 1
    assert push(repo, f"(delete) {'0' * 40} refs/heads/main {old}\n").returncode == 1
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()


def test_hook_scan_ranges_new_remote_and_failures(repo: Repo) -> None:
    old = repo.git("rev-parse", "main")
    _, update, new = private_and_public_updates(repo)
    missing = push(repo, update)
    assert missing.returncode == 1 and "no CI gate receipt" in missing.stderr
    record_gate(repo, new)
    record_snapshot(repo, new)
    assert push(repo, update).returncode == 0
    assert push(repo, update.replace(old, "0" * 40)).returncode == 0
    args = (Path(repo.env["HOME"]) / "scanner-args").read_text()
    assert f"--log-opts={old}..{new}\n" in args
    assert f"--log-opts={new}\n" in args
    assert "--allow-leaks" not in args
    scanner(repo).write_text("#!/bin/sh\nexit 1\n")
    assert push(repo, update).returncode == 1
    result = push(repo, update.replace(old, "1" * 40))
    assert result.returncode == 1 and "fetch the GitHub remote" in result.stderr


def configured_hooks_supported() -> bool:
    """Whether this Git runs configured hooks (`hook.<name>.event`, Git 2.54 or later)."""
    if shutil.which("git") is None:
        return False
    with tempfile.TemporaryDirectory() as directory:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": directory,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        subprocess.run(["git", "init", "-q", directory], env=env, capture_output=True, check=False)
        listed = subprocess.run(
            ["git", "-c", "hook.healthos-probe.event=pre-push"]
            + ["-c", "hook.healthos-probe.command=true", "hook", "list", "pre-push"],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    return "healthos-probe" in listed.stdout.splitlines()


CONFIGURED_HOOKS = configured_hooks_supported()
# Set to 1 where Git 2.54 or later must be present: a missing capability then fails, not skips.
REQUIRE_CONFIGURED_HOOKS = os.environ.get("HEALTHOS_REQUIRE_CONFIGURED_HOOKS") == "1"
configured_hooks = pytest.mark.skipif(
    not CONFIGURED_HOOKS and not REQUIRE_CONFIGURED_HOOKS,
    reason="`make hooks` needs a Git with configured hooks (2.54 or later); "
    "HEALTHOS_REQUIRE_CONFIGURED_HOOKS=1 turns this skip into a failure",
)


@configured_hooks
def test_make_hooks_installs_executable_template(repo: Repo) -> None:
    root = Path(__file__).resolve().parents[1]
    repo.write("Makefile", (root / "Makefile").read_text())
    # Source file's executable mode is part of the installation contract.
    mode = (root / "scripts/hooks/pre-push").stat().st_mode
    (repo.path / "scripts/hooks/pre-push").chmod(mode)
    result = subprocess.run(
        ["make", "hooks"], cwd=repo.path, env=repo.env, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert repo.git("config", "--local", "core.hooksPath") == "scripts/hooks"
    assert os.access(repo.path / "scripts/hooks/pre-push", os.X_OK)


def private_and_public_updates(repo: Repo) -> tuple[str, str, str]:
    """A private branch update, the snapshot update and the snapshot commit."""
    old = repo.git("rev-parse", "main")
    new = repo.git("commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "Fixture snapshot")
    bad = f"refs/heads/eklenti/private {new} refs/heads/other {old}\n"
    return bad, f"refs/heads/github-main {new} refs/heads/main {old}\n", new


@pytest.mark.parametrize("named", [True, False], ids=["named", "address"])
@pytest.mark.parametrize("url", GITHUB_URLS)
def test_every_github_address_meets_the_origin_checks(repo: Repo, url: str, named: bool) -> None:
    """The pushed-to address decides, whatever the remote is called or if it has no name."""
    bad, good, new = private_and_public_updates(repo)
    remote = "public" if named else url
    result = push(repo, bad, remote, url)
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr
    missing = push(repo, good, remote, url)
    assert missing.returncode == 1 and "no CI gate receipt" in missing.stderr
    record_gate(repo, new)
    record_snapshot(repo, new)
    result = push(repo, good, remote, url)
    assert result.returncode == 0, result.stderr
    assert "--log-opts=" in (Path(repo.env["HOME"]) / "scanner-args").read_text()


def test_listed_target_is_allowed_even_with_a_github_looking_name(repo: Repo) -> None:
    """Git's first argument can be the address typed before a rewrite."""
    bad, _, _ = private_and_public_updates(repo)
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    result = push(repo, bad, "https://github.com/owner/project.git", PRIVATE_URL)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("remote", ["mirror", "origin"])
@pytest.mark.parametrize("url", UNKNOWN_URLS)
def test_unknown_push_target_is_refused(repo: Repo, url: str, remote: str) -> None:
    bad, good, new = private_and_public_updates(repo)
    record_gate(repo, new)
    for updates in (bad, good):
        result = push(repo, updates, remote, url)
        assert result.returncode == 1 and "unknown push target" in result.stderr
        assert "healthos.privatePushUrl" in result.stderr
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()


@pytest.mark.parametrize("prefix", ["", "helper::"])
def test_unknown_target_message_hides_credentials(repo: Repo, prefix: str) -> None:
    bad, _, _ = private_and_public_updates(repo)
    secret = "placeholder" + "-credential"
    url = f"{prefix}https://user:{secret}@code.example.invalid/x.git?token={secret}"
    for remote in ("mirror", url):
        result = push(repo, bad, remote, url)
        assert result.returncode == 1 and "unknown push target" in result.stderr
        assert secret not in result.stdout + result.stderr


def test_listed_private_target_stays_free_by_exact_address(repo: Repo) -> None:
    bad, _, _ = private_and_public_updates(repo)
    assert push(repo, bad, "private-mirror", PRIVATE_URL).returncode == 1
    repo.git("config", "--add", "healthos.privatePushUrl", "file:///srv/second/project.git")
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    for remote in ("private-mirror", PRIVATE_URL, "origin"):
        result = push(repo, bad, remote, PRIVATE_URL)
        assert result.returncode == 0, result.stderr
    for near in (PRIVATE_URL + "/", PRIVATE_URL.upper(), PRIVATE_URL.removesuffix(".git")):
        assert push(repo, bad, "private-mirror", near).returncode == 1
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()


@pytest.mark.parametrize(
    "url", ["https://github.com/owner/project.git", "git@github.com:owner/project.git"]
)
def test_listing_cannot_exempt_github(repo: Repo, url: str) -> None:
    bad, _, _ = private_and_public_updates(repo)
    repo.git("config", "--add", "healthos.privatePushUrl", url)
    result = push(repo, bad, "mirror", url)
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "ssh://alias#@github.com/owner/project.git",
        "ssh://alias?@github.com/owner/project.git",
        "helper::ssh://alias#@github.com/owner/project.git",
        "ssh://alias%40github.com/owner/project.git",
        "ssh://github.com%2F@alias.example.invalid/owner/project.git",
    ],
)
def test_listed_github_spelling_requires_the_publication_receipt(repo: Repo, url: str) -> None:
    ssh = scanner(repo).parent / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "hostname code.example.invalid\\n"\n')
    ssh.chmod(0o755)
    _, update, _ = private_and_public_updates(repo)
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    result = push(repo, update, "mirror", url)
    assert result.returncode == 1 and "no CI gate receipt" in result.stderr


@pytest.mark.parametrize("source", ["global", "system", "count", "parameters", "command-option"])
def test_only_repository_config_can_list_a_private_address(repo: Repo, source: str) -> None:
    key = "healthos.privatePushUrl"
    if source == "command-option":
        local_mirror = installed_hook(repo)
        result = subprocess.run(
            [
                "git",
                "-c",
                f"{key}={local_mirror.as_uri()}",
                "push",
                "--dry-run",
                local_mirror.as_uri(),
                "eklenti/x",
            ],
            cwd=repo.path,
            env=repo.env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1 and "unknown push target" in result.stderr
        assert remote_refs(local_mirror, repo) == ""
        return
    if source in {"global", "system"}:
        config = Path(repo.env["HOME"]) / "extra-config"
        repo.git("config", "--file", str(config), key, PRIVATE_URL)
        repo.env[f"GIT_CONFIG_{source.upper()}"] = str(config)
        if source == "system":
            del repo.env["GIT_CONFIG_NOSYSTEM"]
    elif source == "count":
        repo.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0=PRIVATE_URL)
    else:
        repo.env["GIT_CONFIG_PARAMETERS"] = f"'{key}={PRIVATE_URL}'"
    bad, _, _ = private_and_public_updates(repo)
    result = push(repo, bad, "mirror", PRIVATE_URL)
    assert result.returncode == 1 and "unknown push target" in result.stderr


def test_private_list_discards_whole_control_character_values_once(repo: Repo) -> None:
    for value in (f"{PRIVATE_URL}\nfile:///srv/second.git", "file:///srv/third\t.git"):
        repo.git("config", "--local", "--add", "healthos.privatePushUrl", value)
    bad, _, _ = private_and_public_updates(repo)
    result = push(repo, bad, "mirror", PRIVATE_URL)
    assert refused(result, "pre-push", "unknown-target")
    # Notices are printed only with an approval; this push is refused, so none.
    assert "values containing control characters" not in result.stderr
    assert PRIVATE_URL not in result.stdout + result.stderr
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    result = push(repo, bad, "mirror", PRIVATE_URL)
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("values containing control characters") == 1


@pytest.mark.parametrize(
    "hostname, refused", [("github.com", True), ("code.example.invalid", False)]
)
def test_listed_ssh_alias_is_resolved(repo: Repo, hostname: str, refused: bool) -> None:
    """An ssh_config alias may point at GitHub; ssh -G reports the host it really connects to."""
    fake = scanner(repo).parent / "ssh"
    fake.write_text(f'#!/bin/sh\n[ "$1" = -G ] && printf "user git\\nhostname {hostname}\\n"\n')
    fake.chmod(0o755)
    bad, _, _ = private_and_public_updates(repo)
    url = "git@code-alias:owner/project.git"
    repo.git("config", "--add", "healthos.privatePushUrl", url)
    result = push(repo, bad, "mirror", url)
    assert result.returncode == int(refused), result.stderr
    assert ("GitHub accepts only" in result.stderr) is refused


@pytest.mark.parametrize("source", ["config", "environment"])
def test_listed_ssh_uses_git_command_user_and_port(repo: Repo, source: str) -> None:
    ssh = scanner(repo).parent / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "hostname code.example.invalid\\n"\n')
    ssh.chmod(0o755)
    configured = ssh.with_name("configured ssh")
    configured.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/ssh-args"\nprintf "hostname ssh.github.com\\n"\n'
    )
    configured.chmod(0o755)
    command = f"{shlex.quote(str(configured))} 'fixed argument'"
    if source == "config":
        repo.git("config", "core.sshCommand", command)
    else:
        repo.git("config", "core.sshCommand", str(ssh))
        repo.env["GIT_SSH_COMMAND"] = command
    bad, _, _ = private_and_public_updates(repo)
    url = "ssh://Fixture@Code-Alias.example.invalid:2222/owner/project.git"
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    result = push(repo, bad, "mirror", url)
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr
    assert (Path(repo.env["HOME"]) / "ssh-args").read_text().splitlines() == [
        "fixed argument",
        "-G",
        "-o",
        "BatchMode=yes",
        "-p",
        "2222",
        "Fixture@Code-Alias.example.invalid",
    ]


def listed_ssh_probe(repo: Repo, body: str) -> str:
    ssh = scanner(repo).parent / "ssh"
    ssh.write_text(f"#!/bin/sh\n{body}\n")
    ssh.chmod(0o755)
    repo.env["GIT_SSH_COMMAND"] = str(ssh)
    url = "ssh://fixture@code-alias.example.invalid/owner/project.git"
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    return url


def test_ssh_lookup_sees_eof_and_hook_checks_the_whole_ref_batch(repo: Repo) -> None:
    url = listed_ssh_probe(
        repo,
        'if IFS= read -r update; then echo input; else echo eof; fi > "$HOME/ssh-input"\n'
        'printf "hostname github.com\\n"',
    )
    old = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--detach")
    repo.commit("release fixture", {"pyproject.toml": '[project]\nversion = "9.0.0"\n'})
    oid = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    zero = "0" * 40
    batch = (
        f"refs/heads/github-main {oid} refs/heads/main {old}\n"
        f"refs/heads/github-main {oid} refs/heads/snapshot/v9.0.0 {zero}\n"
        f"refs/tags/v9.0.0 {oid} refs/tags/v9.0.0 {zero}\n"
    )
    delete = f"(delete) {zero} refs/heads/snapshot/v8.0.0 {old}\n"
    result = push(repo, batch + delete, "mirror", url)
    evidence = Path(repo.env["HOME"])
    assert (evidence / "ssh-input").read_text() == "eof\n"
    assert result.returncode == 0, result.stderr
    ranges = (evidence / "scanner-args").read_text().splitlines()
    assert ranges.count(f"--log-opts={old}..{oid}") == 1
    assert ranges.count(f"--log-opts={oid}") == 2
    result = push(repo, batch + delete.replace("snapshot/v8.0.0", "main"), "mirror", url)
    assert result.returncode == 1 and "GitHub accepts only" in result.stderr
    assert (evidence / "scanner-args").read_text().splitlines() == ranges


@pytest.mark.parametrize("damage", ["extra-field", "incomplete", "nul", "zero-without-delete"])
def test_invalid_ref_list_is_refused_before_private_exemption(repo: Repo, damage: str) -> None:
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    _, update, oid = private_and_public_updates(repo)
    updates = {
        "extra-field": update.rstrip("\n") + " extra\n",
        "incomplete": update.rstrip("\n"),
        "nul": update + "\0",
        "zero-without-delete": update.replace(oid, "0" * 40),
    }
    result = push(repo, updates[damage], "mirror", PRIVATE_URL)
    assert result.returncode == 1 and "Git ref" in result.stderr


def test_listed_ssh_lookup_enforces_ten_second_deadline(repo: Repo) -> None:
    url = listed_ssh_probe(repo, 'sleep 13\nprintf "hostname code.example.invalid\\n"')
    bad, _, _ = private_and_public_updates(repo)
    start = time.monotonic()
    result = push(repo, bad, "mirror", url, timeout=16)
    elapsed = time.monotonic() - start
    assert result.returncode == 1 and "timed out after 10 seconds" in result.stderr
    assert 9.5 <= elapsed < 13


@pytest.mark.parametrize("directive", ["proxycommand", "proxyjump"])
def test_listed_ssh_requires_a_direct_connection(repo: Repo, directive: str) -> None:
    marker = "fixture-proxy-credential"
    bad, _, _ = private_and_public_updates(repo)
    for setting in (marker, "none"):
        url = listed_ssh_probe(
            repo, f'printf "hostname code.example.invalid\\n{directive} {setting}\\n"'
        )
        result = push(repo, bad, "mirror", url)
        if setting == "none":
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode == 1 and "require a direct connection" in result.stderr
            assert marker not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "probe, message",
    [
        ('printf "hostname code.example.invalid\\n"\nexit 1', "lookup failed"),
        ('printf "user fixture\\n"', "did not prove a hostname"),
        (
            'printf "hostname code.example.invalid\\nhostname other.example.invalid\\n"',
            "did not prove a hostname",
        ),
    ],
    ids=["failure", "missing-hostname", "ambiguous-hostname"],
)
def test_unproven_private_ssh_lookup_is_refused(repo: Repo, probe: str, message: str) -> None:
    fake = scanner(repo).parent / "ssh"
    fake.write_text(f"#!/bin/sh\n{probe}\n")
    fake.chmod(0o755)
    repo.env["GIT_SSH_COMMAND"] = str(fake)
    bad, _, _ = private_and_public_updates(repo)
    url = "fixture@code-alias.example.invalid:owner/project.git"
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    result = push(repo, bad, "mirror", url)
    assert result.returncode == 1 and message in result.stderr


def test_git_ssh_wrapper_cannot_vouch_for_listed_private_target(repo: Repo) -> None:
    fake = scanner(repo).parent / "ssh"
    fake.write_text('#!/bin/sh\nprintf "hostname code.example.invalid\\n"\n')
    fake.chmod(0o755)
    repo.env["GIT_SSH"] = str(fake)
    bad, _, _ = private_and_public_updates(repo)
    url = "fixture@code-alias.example.invalid:owner/project.git"
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", url)
    result = push(repo, bad, "mirror", url)
    assert refused(result, "pre-push", "private-ssh-unverifiable")


def test_listed_remote_with_receive_pack_override_is_refused(repo: Repo) -> None:
    repo.git("remote", "add", "mirror", PRIVATE_URL)
    repo.git("config", "remote.mirror.receivepack", "git-receive-pack")
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    bad, _, _ = private_and_public_updates(repo)
    result = push(repo, bad, "mirror", PRIVATE_URL)
    assert result.returncode == 1 and "remote.<name>.receivepack" in result.stderr
    assert push(repo, bad, PRIVATE_URL, PRIVATE_URL).returncode == 0


@pytest.mark.parametrize("lineage", ["remote", "dev", "live"])
def test_github_rejects_new_private_ancestry_after_excluding_advertised_commits(
    repo: Repo, lineage: str
) -> None:
    repo.commit("previously published", {"public.txt": "fixture\n"})
    published = repo.git("rev-parse", "HEAD")
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.commit("private fixture", {"private.txt": "fixture\n"})
    private = repo.git("rev-parse", "HEAD")
    if lineage == "remote":
        repo.git("remote", "add", "mirror", "file:///srv/fetch.git")
        repo.git("config", "remote.mirror.pushurl", PRIVATE_URL)
        repo.git("update-ref", "refs/remotes/mirror/topic", private)
    else:
        repo.git("update-ref", f"refs/heads/{lineage}", private)
    repo.git("switch", "--detach")
    repo.git("update-ref", "refs/heads/main", published)
    repo.commit("candidate fixture", {"pyproject.toml": '[project]\nversion = "9.0.0"\n'})
    candidate = repo.git("rev-parse", "HEAD")
    record_gate(repo, candidate)
    update = f"refs/heads/github-main {candidate} refs/heads/snapshot/v9.0.0 {published}\n"
    result = push(repo, update)
    assert result.returncode == 1 and "1 new private commit" in result.stderr
    witness = "refs/remotes/mirror/topic" if lineage == "remote" else f"refs/heads/{lineage}"
    # The private ref is named only in the owner-only diagnostic file, never on either stream.
    assert witness in repo.diagnostics(result)
    assert witness not in result.stdout + result.stderr
    assert candidate not in result.stdout + result.stderr
    assert "scripts/github_snapshot.sh" in result.stderr
    assert "private.txt" not in result.stdout + result.stderr
    assert not (Path(repo.env["HOME"]) / "scanner-args").exists()
    record_gate(repo, published)
    record_snapshot(repo, published)
    result = push(repo, f"refs/heads/github-main {published} refs/heads/main {published}\n")
    assert result.returncode == 0, result.stderr


def test_git_advertised_base_for_a_later_ref_counts_for_the_entire_batch(repo: Repo) -> None:
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.commit("previous candidate fixture", {"fixture.txt": "public note\n"})
    old = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/heads/dev", old)
    repo.git("switch", "--detach")
    repo.commit("candidate fixture", {"pyproject.toml": '[project]\nversion = "9.0.0"\n'})
    new = repo.git("rev-parse", "HEAD")
    record_gate(repo, new)
    record_snapshot(repo, new)
    result = push(
        repo,
        f"refs/heads/github-main {new} refs/heads/snapshot/v9.0.0 {'0' * 40}\n"
        f"refs/heads/github-main {new} refs/heads/main {old}\n",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("remote", ["other-public-remote", "non-github-fetch"])
def test_github_ignores_tracking_refs_without_a_github_fetch_for_this_remote(
    repo: Repo, remote: str
) -> None:
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    fetch_url = GITHUB_URL if remote == "other-public-remote" else PRIVATE_URL
    repo.git("remote", "add", "tracking", fetch_url)
    repo.git("config", "remote.tracking.pushurl", GITHUB_URL)
    repo.commit("private fixture", {"private.txt": "synthetic note\n"})
    oid = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/heads/dev", oid)
    repo.git("update-ref", "refs/remotes/tracking/main", oid)
    record_gate(repo, oid)
    target = "published" if remote == "other-public-remote" else "tracking"
    result = push(repo, f"refs/heads/github-main {oid} refs/heads/main {'0' * 40}\n", target)
    assert result.returncode == 1 and "new private commit" in result.stderr


@pytest.mark.parametrize("annotated", [False, True])
def test_github_repointed_tracking_ref_is_not_evidence_of_publication(
    repo: Repo, annotated: bool
) -> None:
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("switch", "-c", "private-topic")
    repo.commit("private fixture", {"private.txt": "synthetic note\n"})
    oid = repo.git("rev-parse", "HEAD")
    ref = "refs/remotes/published/main"
    if annotated:
        repo.git("tag", "-a", "-m", "synthetic note", "tracking", oid)
    repo.git("update-ref", ref, "refs/tags/tracking" if annotated else oid)
    repo.git("update-ref", "refs/heads/github-main", oid)
    record_gate(repo, oid)
    result = push(repo, f"refs/heads/github-main {oid} refs/heads/main {'0' * 40}\n", "published")
    assert result.returncode == 1
    assert "1 new private commit" in result.stderr
    assert "refs/heads/private-topic" not in result.stdout + result.stderr
    assert "refs/heads/private-topic" in repo.diagnostics(result)


def test_github_reports_skipped_ancestry_on_success_in_public_only_clone(repo: Repo) -> None:
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("switch", "--detach")
    for branch in ("dev", "main", "eklenti/apple", "eklenti/x"):
        repo.git("branch", "-D", branch)
    base = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/remotes/published/main", base)
    oid = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    update = f"refs/heads/github-main {oid} refs/heads/main {base}\n"
    result = push(repo, update)
    assert result.returncode == 1 and "ancestry check skipped" not in result.stderr
    record_gate(repo, oid)
    record_snapshot(repo, oid)
    result = push(repo, update)
    assert result.returncode == 0
    assert result.stderr.splitlines() == [
        "pre-push: GitHub ancestry check skipped because there are no private refs"
    ]


def test_fresh_root_with_the_same_tree_as_private_history_passes_ancestry(repo: Repo) -> None:
    """The ancestry check alone cannot see the private tree under a new ID (it still passes);
    the whole hook now refuses it for missing snapshot evidence."""
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    tree = repo.git("rev-parse", "dev^{tree}")
    root = repo.git("commit-tree", tree, "-m", "Synthetic root fixture")
    assert root != repo.git("rev-parse", "dev")
    repo.git("update-ref", "refs/heads/github-main", root)
    record_gate(repo, root)
    private = [
        ref
        for ref in repo.git(
            "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"
        ).split()
        if ref != "refs/heads/github-main"
    ]
    assert private and repo.git("rev-list", "--count", root, "--not", *private) == "1"
    result = push(repo, f"refs/heads/github-main {root} refs/heads/main {'0' * 40}\n")
    assert result.returncode == 1
    assert "new private commit" not in result.stderr
    assert "ancestry check skipped" not in result.stderr
    assert f"--log-opts={root}\n" in (Path(repo.env["HOME"]) / "scanner-args").read_text()
    assert refused_without_receipt(repo, result, root, via="hook")
    assert "GitHub push lacks valid snapshot receipts" in result.stderr


def test_github_checks_annotated_tag_ancestry(repo: Repo) -> None:
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    old = repo.git("rev-parse", "HEAD")
    repo.commit("release fixture", {"pyproject.toml": '[project]\nversion = "9.0.0"\n'})
    commit = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--detach")
    repo.git("update-ref", "refs/heads/main", old)
    for branch in ("dev", "github-main"):
        repo.git("update-ref", f"refs/heads/{branch}", commit)
    ref = "refs/tags/v9.0.0"
    repo.git("tag", "-a", "-m", "fixture", "v9.0.0", commit)
    tag = repo.git("rev-parse", ref)
    record_gate(repo, commit)
    delete = f"(delete) {'0' * 40} refs/heads/snapshot/v8.0.0 {old}\n"
    result = push(repo, f"{ref} {tag} {ref} {'0' * 40}\n" + delete)
    assert result.returncode == 1 and "1 new private commit" in result.stderr
    assert "refs/heads/dev" not in result.stdout + result.stderr
    assert tag not in result.stdout + result.stderr
    assert "refs/heads/dev" in repo.diagnostics(result)


def installed_hook(repo: Repo) -> Path:
    """Install the hook as `make hooks` does and route ssh to a local bare repository."""
    hook = repo.path / "scripts/hooks/pre-push"
    hook.chmod(0o755)
    repo.git("config", "core.hooksPath", "scripts/hooks")
    remote = repo.path.parent / "remote.git"
    repo.git("init", "-q", "--bare", str(remote))
    fake_ssh = Path(repo.env["HOME"]) / "fake-ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        "for arg do command=$arg; done\n"
        'case "$command" in\n'
        '    "git-receive-pack "*) exec git receive-pack "$FAKE_SSH_REMOTE" ;;\n'
        '    "git-upload-pack "*) exec git upload-pack "$FAKE_SSH_REMOTE" ;;\n'
        "    *) exit 8 ;;\n"
        "esac\n"
    )
    fake_ssh.chmod(0o755)
    repo.env.update(
        GIT_SSH_COMMAND=f"{shlex.quote(str(fake_ssh))} 'fixed argument'",
        GIT_SSH_VARIANT="ssh",
        GIT_ALLOW_PROTOCOL="file:ssh",
        FAKE_SSH_REMOTE=str(remote),
    )
    del repo.env["FIXTURE_LS_REMOTE"]
    return remote


def git_push(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "push", *args],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )


def remote_refs(remote: Path, repo: Repo) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(remote), "for-each-ref"],
        env=repo.env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def seed_disjoint_snapshot(repo: Repo) -> None:
    """Keep the installed-hook publication fixture outside dev's history."""
    tree = repo.git("hash-object", "-w", "-t", "tree", os.devnull)
    root = repo.git("commit-tree", tree, "-m", "Published fixture")
    repo.git("update-ref", "refs/heads/github-main", root)


GITHUB_ROUTES = {
    "address": ([], "ssh://git@GitHub.com:22/owner/project.git"),
    "named": ([("remote.public.url", "git@github.com:owner/project.git")], "public"),
    "insteadOf": (
        [("remote.public.url", "pub:owner/project.git"), ("url.git@github.com:.insteadOf", "pub:")],
        "public",
    ),
    "pushInsteadOf": (
        [
            ("remote.public.url", "readonly:owner/project.git"),
            ("url.ssh://git@github.com/.pushInsteadOf", "readonly:"),
        ],
        "public",
    ),
    "pushurl": (
        [
            ("remote.public.url", PRIVATE_URL),
            ("remote.public.pushurl", "git@github.com:owner/project"),
            ("healthos.privatePushUrl", PRIVATE_URL),
        ],
        "public",
    ),
}


@pytest.mark.parametrize("route", GITHUB_ROUTES)
def test_real_push_to_github_meets_the_origin_checks(repo: Repo, route: str) -> None:
    """Through git itself, with ssh served by a local bare repository: no network."""
    remote = installed_hook(repo)
    seed_disjoint_snapshot(repo)
    settings, target = GITHUB_ROUTES[route]
    for key, value in settings:
        repo.git("config", "--add", key, value)
    result = git_push(repo, target, "eklenti/x:refs/heads/other")
    assert result.returncode != 0 and "new private commit" in result.stderr
    assert remote_refs(remote, repo) == ""
    record_gate(repo, repo.git("rev-parse", "github-main"))
    record_snapshot(repo, repo.git("rev-parse", "github-main"))
    result = git_push(repo, target, "github-main:refs/heads/main")
    assert result.returncode == 0, result.stderr
    assert repo.git("rev-parse", "github-main") in remote_refs(remote, repo)


def test_real_push_to_listed_private_target_stays_free(repo: Repo) -> None:
    installed_hook(repo)
    listed = repo.path.parent / "listed.git"
    unlisted = repo.path.parent / "unlisted.git"
    for bare in (listed, unlisted):
        repo.git("init", "-q", "--bare", str(bare))
    repo.git("remote", "add", "mirror", listed.as_uri())
    repo.git("remote", "add", "other", unlisted.as_uri())
    repo.git("config", "--add", "healthos.privatePushUrl", listed.as_uri())
    result = git_push(repo, "mirror", "eklenti/x")
    assert result.returncode == 0, result.stderr
    assert repo.git("rev-parse", "eklenti/x") in remote_refs(listed, repo)
    for target in ("other", str(unlisted)):
        result = git_push(repo, target, "eklenti/x")
        assert result.returncode != 0 and "unknown push target" in result.stderr
    assert remote_refs(unlisted, repo) == ""


def test_git_dry_run_uses_the_same_destination_checks(repo: Repo) -> None:
    public = installed_hook(repo)
    seed_disjoint_snapshot(repo)
    private = repo.path.parent / "private.git"
    repo.git("init", "-q", "--bare", str(private))
    repo.git("remote", "add", "origin", private.as_uri())
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", private.as_uri())
    for options in (("--dry-run",), ()):
        denied = git_push(repo, *options, "published", "github-main:refs/heads/main")
        assert denied.returncode != 0 and "no CI gate receipt" in denied.stderr
        assert remote_refs(public, repo) == ""
        allowed = git_push(repo, *options, "origin", "eklenti/x")
        assert allowed.returncode == 0, allowed.stderr
        refs = remote_refs(private, repo)
        if options:
            assert refs == ""
        else:
            assert repo.git("rev-parse", "eklenti/x") in refs
