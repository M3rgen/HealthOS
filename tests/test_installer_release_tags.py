"""Run the signed bootstrap paths with real Git and disposable Ed25519 signing keys."""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_installer_unix import BASH
from test_installer_verification import Installer
from test_installer_windows import IS_WINDOWS, ROOT, install_fake, needs_pwsh, pwsh
from test_installer_windows import checkout as checkout
from test_installer_windows import home as home

TAG = "v98.12.34"
OTHER = "v98.12.35"
UNSIGNED = "v98.12.36"
LIGHTWEIGHT = "v98.12.37"
CORRUPT = "v98.12.38"
ALIAS = "v98.12.39"
MESSAGE = "synthetic release fixture"
SIGNERS = 'healthos-release namespaces="git" '
REPO_URL = "https://github.com/M3rgen/HealthOS.git"


def fingerprint(public):
    blob = base64.b64decode(public.split()[1], validate=True)
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def test_embedded_signers_and_documented_fingerprint_match():
    allowed = (ROOT / "deploy/release-signers").read_text()
    assert allowed.startswith(SIGNERS) and allowed.count("\n") == 1
    public = allowed.removeprefix(SIGNERS).rstrip("\n")
    assert re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", public)
    for name, marker in [
        ("install.sh", r"^RELEASE_SIGNER_PUBLIC='([^']+)'$"),
        ("install.ps1", r"^\$ReleaseSignerPublic = '([^']+)'$"),
    ]:
        match = re.search(marker, (ROOT / name).read_text(), re.MULTILINE)
        assert match and match[1] == public
    for name in (
        "README.md",
        "docs/INSTALL.md",
        "docs/INSTALL.tr.md",
        "docs/AI_INSTALL.md",
        "docs/DEVELOPMENT.md",
        "install.sh",
    ):
        assert fingerprint(public) in (ROOT / name).read_text()


def run_checked(argv, env, cwd, payload=None):
    result = subprocess.run(
        argv, env=env, cwd=cwd, input=payload, capture_output=True, timeout=30, check=False
    )
    assert result.returncode == 0, (
        f"{argv[0]} must support SSH tag signing/verification: "
        f"{result.stderr.decode(errors='replace')}"
    )
    return result.stdout


def build_repository(repo, scratch, git, keygen, env):
    def run(*args, payload=None):
        return run_checked([git, *args], env, repo, payload).decode().strip()

    run("init", "--initial-branch=main")
    run("config", "user.name", "Release Fixture")
    run("config", "user.email", "release@example.invalid")
    key_files = [scratch / "trusted", scratch / "other"]
    publics = []
    for key in key_files:
        run_checked([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], env, repo)
        publics.append(" ".join(key.with_suffix(".pub").read_text().split()[:2]))
    (repo / "deploy/release-signers").write_text(SIGNERS + publics[1] + "\n")
    if not (repo / "install.sh").exists():
        shutil.copyfile(ROOT / "install.sh", repo / "install.sh")
    common = repo / "deploy/windows/common.ps1"
    common.write_text(
        "if ($env:TAG_CHILD_MARKER) { [IO.File]::WriteAllText($env:TAG_CHILD_MARKER, 'ran') }\n"
        + common.read_text()
    )
    backup = repo / "scripts/backup.sh"
    backup.write_bytes(backup.read_bytes().replace(b"\r\n", b"\n"))
    run("add", ".")
    tree = run("write-tree")
    identity = "Release Fixture <release@example.invalid> 1700000000 +0000"
    header = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n"
    first = run(
        "hash-object", "-w", "-t", "commit", "--stdin", payload=(header + "\nFirst\n").encode()
    )
    second = run(
        "hash-object", "-w", "-t", "commit", "--stdin", payload=(header + "\nSecond\n").encode()
    )
    run("update-ref", "refs/heads/main", second)
    run("update-ref", "refs/heads/fixture-branch", first)
    for name, key in zip((TAG, OTHER, CORRUPT), (*key_files, key_files[0]), strict=True):
        run(
            "-c",
            "gpg.format=ssh",
            "-c",
            f"gpg.ssh.program={keygen}",
            "-c",
            f"user.signingkey={key}",
            "tag",
            "-s",
            "-m",
            MESSAGE,
            name,
            first,
        )
    for key in key_files:
        key.unlink()
    run("tag", "-a", "-m", MESSAGE, UNSIGNED, first)
    run("tag", LIGHTWEIGHT, first)
    run("update-ref", f"refs/tags/{ALIAS}", run("rev-parse", f"refs/tags/{TAG}"))
    data = run_checked([git, "cat-file", "tag", f"refs/tags/{CORRUPT}"], env, repo)
    broken = run(
        "hash-object",
        "-w",
        "-t",
        "tag",
        "--stdin",
        payload=data.replace(MESSAGE.encode(), b"changed signed payload"),
    )
    run("update-ref", f"refs/tags/{CORRUPT}", broken)
    return first, second, *publics


REAL_GIT = """
import json
import os
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["GIT_CALLS"], "a") as log:
    print(json.dumps(args), file=log)
if args == ["--version"] and os.environ.get("FIXTURE_OLD_GIT"):
    print("git version 2.33.9")
    sys.exit()
sys.exit(subprocess.call([os.environ["FIXTURE_REAL_GIT"], *args]))
"""


@pytest.fixture(
    params=[
        pytest.param(
            "unix", marks=pytest.mark.skipif(IS_WINDOWS or BASH is None, reason="Unix Bash needed")
        ),
        pytest.param("windows", marks=needs_pwsh),
    ]
)
def signed_bootstrap(request, tmp_path, checkout, home):
    git = shutil.which("git")
    keygen = shutil.which("ssh-keygen")
    assert git and keygen, "SSH tag tests require Git 2.34+ and OpenSSH ssh-keygen"
    installer = Installer(tmp_path, checkout, home, request.param)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    global_config = tmp_path / "synthetic.gitconfig"
    env = installer.env
    env.update(
        TMPDIR=str(scratch),
        TEMP=str(scratch),
        TMP=str(scratch),
        GIT_CONFIG_GLOBAL=str(global_config),
        GIT_CONFIG_NOSYSTEM="1",
        FIXTURE_REAL_GIT=git,
        TAG_CHILD_MARKER=str(tmp_path / "cloned-code-ran"),
    )
    if request.param == "windows":
        # Prime PowerShell's own first-run state before testing the installer's writes.
        result = pwsh("-Command", "$null", env=env, cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
    install_fake(tmp_path / "tools", "git", REAL_GIT)
    head, second, trusted, other = build_repository(checkout, scratch, git, keygen, env)
    run_checked(
        [
            git,
            "config",
            "--file",
            str(global_config),
            f"url.{checkout.as_uri()}.insteadOf",
            REPO_URL,
        ],
        env,
        checkout,
    )
    return SimpleNamespace(
        installer=installer,
        head=head,
        second=second,
        public=trusted,
        other=other,
        scratch=scratch,
        git=git,
        keygen=keygen,
        config=global_config,
        target=tmp_path / "new parent" / "new checkout",
    )


def invoke(fixture, ref, *args, target=None):
    return fixture.installer.run(
        "--dir", str(target or fixture.target), "--ref", ref, "--no-start", *args
    )


def outside_clone(fixture):
    installer = fixture.installer
    ps_cache = Path(installer.env["HOME"]) / ".cache/powershell"
    return {
        path: path.read_bytes() if path.is_file() else None
        for path in installer.root.rglob("*")
        if fixture.target not in (*path.parents, path)
        and ps_cache not in (*path.parents, path)
        and path not in (installer.git_log, installer.docker_log, ps_cache.parent)
    }


@pytest.mark.parametrize(
    ("ref", "detail"),
    [
        (OTHER, "signature"),
        (UNSIGNED, "no signature"),
        (LIGHTWEIGHT, "lightweight tag"),
        (CORRUPT, "signature"),
        (ALIAS, "signed tag name"),
    ],
)
def test_rejected_tag_leaves_no_checkout_or_external_installation(signed_bootstrap, ref, detail):
    fixture = signed_bootstrap
    before = outside_clone(fixture)
    result = invoke(fixture, ref, "--signer-key", fixture.public, "--apple-receiver", "yes")
    assert result.returncode == 1, result.stdout + result.stderr
    for field in (ref, REPO_URL, fingerprint(fixture.public), detail):
        assert field in result.stderr
    assert not fixture.target.parent.exists()
    assert outside_clone(fixture) == before
    assert not [
        args for args, *_ in fixture.installer.calls("docker") if args[0] in {"up", "run", "build"}
    ]


def test_signed_tag_and_expected_commit_must_both_pass(signed_bootstrap):
    fixture = signed_bootstrap
    before = outside_clone(fixture)
    result = invoke(fixture, TAG, "--signer-key", fixture.public, "--expect-commit", fixture.second)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"expected {fixture.second}, found {fixture.head}" in result.stderr
    assert outside_clone(fixture) == before
    result = invoke(fixture, TAG, "--signer-key", fixture.public, "--expect-commit", fixture.head)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (fixture.target / ".env").exists()
    calls = fixture.installer.calls("git")
    assert next(i for i, cmd in enumerate(calls) if "verify-tag" in cmd) < next(
        i for i, cmd in enumerate(calls) if "checkout" in cmd
    )
    assert "Content was not verified" not in result.stdout
    assert not list(fixture.installer.root.rglob(".healthos-tag.*"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_existing_head_must_equal_the_verified_tag_commit(signed_bootstrap, dry_run):
    fixture = signed_bootstrap
    installer = fixture.installer
    before = outside_clone(fixture)
    flags = ("--dry-run",) if dry_run else ()
    result = invoke(fixture, TAG, "--signer-key", fixture.public, *flags, target=installer.repo)
    assert result.returncode == 1, result.stdout + result.stderr
    for detail in (
        f"HEAD {fixture.second}",
        f"tag commit {fixture.head}",
        fingerprint(fixture.public),
    ):
        assert detail in result.stderr
    assert outside_clone(fixture) == before
    assert any("verify-tag" in args for args in installer.calls("git"))
    assert not Path(installer.env["TAG_CHILD_MARKER"]).exists()
    assert not list(fixture.scratch.glob(".healthos-tag.*"))


def test_dry_run_tag_verification_refuses_checkout_without_git_metadata(signed_bootstrap):
    fixture = signed_bootstrap
    installer = fixture.installer
    target = fixture.target
    shutil.copytree(installer.repo, target, ignore=shutil.ignore_patterns(".git"))
    result = invoke(fixture, TAG, "--verify-tag", "--dry-run", target=target)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tag ref absent" in result.stderr
    assert any("show-ref" in args for args in installer.calls("git"))
    assert not Path(installer.env["TAG_CHILD_MARKER"]).exists()
    assert not (target / ".env.dry-run").exists()
    assert not list(fixture.scratch.glob(".healthos-tag.*"))


@pytest.mark.parametrize("trusted", [False, True])
def test_dry_run_existing_tag_checks_the_signature_before_loading_helper(signed_bootstrap, trusted):
    fixture = signed_bootstrap
    installer = fixture.installer
    run_checked(
        [fixture.git, "update-ref", "refs/heads/main", fixture.head], installer.env, installer.repo
    )
    signer = fixture.public if trusted else fixture.other
    result = invoke(fixture, TAG, "--signer-key", signer, "--dry-run", target=installer.repo)
    assert result.returncode == (0 if trusted else 1), result.stdout + result.stderr
    assert "Content was not verified" not in result.stdout
    assert (installer.repo / ".env.dry-run").exists() is trusted
    if installer.platform == "windows":
        assert Path(installer.env["TAG_CHILD_MARKER"]).exists() is trusted
    assert any("verify-tag" in args for args in installer.calls("git"))
    if not trusted:
        assert "Tag verification failed" in result.stderr
        assert fingerprint(signer) in result.stderr
    assert not list(fixture.scratch.glob(".healthos-tag.*"))


def local_git(fixture, *args):
    installer = fixture.installer
    return run_checked([fixture.git, *args], installer.env, installer.repo)


@pytest.mark.parametrize(
    ("change", "flags"),
    [
        ("modified", ("--expect-commit",)),
        ("modified", ("--signer-key",)),
        ("modified", ("--dry-run", "--expect-commit")),
        ("modified", ("--dry-run", "--signer-key")),
        ("staged", ("--expect-commit",)),
        ("deleted", ("--expect-commit",)),
        ("skip-worktree", ("--expect-commit",)),
        ("assume-unchanged", ("--expect-commit",)),
    ],
)
def test_verified_install_refuses_tracked_changes_before_using_the_checkout(
    signed_bootstrap, change, flags
):
    fixture = signed_bootstrap
    installer = fixture.installer
    name = "scripts/backup.sh"
    path = installer.repo / name
    original = path.read_bytes()
    local_git(fixture, "update-ref", "refs/heads/main", fixture.head)
    if change in ("staged", "modified"):
        path.write_bytes(original + b"\n# Synthetic worktree edit.\n")
        if change == "staged":
            local_git(fixture, "add", "--", name)
            path.write_bytes(original)
    elif change == "deleted":
        path.unlink()
    else:
        local_git(fixture, "update-index", f"--{change}", "--", name)
    # Pointing Git at a different index cannot hide the flags or staged content.
    pristine_index = fixture.scratch / "alternate-index"
    if change in ("skip-worktree", "assume-unchanged", "staged"):
        run_checked(
            [fixture.git, "read-tree", "HEAD"],
            {**installer.env, "GIT_INDEX_FILE": str(pristine_index)},
            installer.repo,
        )
        installer.env["GIT_INDEX_FILE"] = str(pristine_index)
    before = outside_clone(fixture)
    pin = fixture.head if flags[-1] == "--expect-commit" else fixture.public
    result = invoke(fixture, TAG, *flags, pin, target=installer.repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Worktree verification failed" in result.stderr
    assert name in result.stderr
    assert outside_clone(fixture) == before
    assert not installer.calls("docker")
    calls = installer.calls("git")
    verification = "rev-parse" if flags[-1] == "--expect-commit" else "verify-tag"
    assert next(i for i, cmd in enumerate(calls) if verification in cmd) < next(
        i for i, cmd in enumerate(calls) if "diff" in cmd
    )


def test_verified_reinstall_accepts_untracked_state_and_git_line_ending_conversion(
    signed_bootstrap,
):
    fixture = signed_bootstrap
    installer = fixture.installer
    local_git(fixture, "update-ref", "refs/heads/main", fixture.head)
    local_git(fixture, "config", "core.autocrlf", "true")
    path = installer.repo / "scripts/backup.sh"
    crlf = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    path.write_bytes(crlf)
    local = installer.repo / "local-note.txt"
    local.write_bytes(b"synthetic local state\n")
    for _ in range(2):
        result = invoke(fixture, TAG, "--expect-commit", fixture.head, target=installer.repo)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (installer.repo / ".env").is_file()
    assert path.read_bytes() == crlf
    assert local.read_bytes() == b"synthetic local state\n"
    assert local_git(fixture, "ls-files", "--eol", "scripts/backup.sh").split()[:2] == [
        b"i/lf",
        b"w/crlf",
    ]
    assert local_git(fixture, "hash-object", "scripts/backup.sh") == local_git(
        fixture, "rev-parse", "HEAD:scripts/backup.sh"
    )


def test_unverified_install_accepts_local_changes_with_the_source_warning(signed_bootstrap):
    fixture = signed_bootstrap
    installer = fixture.installer
    path = installer.repo / "scripts/backup.sh"
    edited = path.read_bytes() + b"\n# Synthetic worktree edit.\n"
    path.write_bytes(edited)
    result = invoke(fixture, TAG, target=installer.repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Content was not verified" in result.stdout
    assert (installer.repo / ".env").is_file()
    assert path.read_bytes() == edited
    assert not any("diff" in cmd for cmd in installer.calls("git"))


def test_worktree_diagnostics_limit_the_list_of_paths(signed_bootstrap):
    fixture = signed_bootstrap
    installer = fixture.installer
    names = [f"synthetic staged path {number:02}.txt" for number in range(12)]
    for name in names:
        (installer.repo / name).write_text("synthetic worktree fixture")
    local_git(fixture, "add", "--", *names)
    result = invoke(fixture, TAG, "--expect-commit", fixture.second, target=installer.repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert all(name in result.stderr for name in names[:10])
    assert all(name not in result.stderr for name in names[10:])
    assert "and 2 more" in result.stderr
    assert not (installer.repo / ".env").exists()


def test_worktree_check_does_not_run_an_external_git_clean_filter(signed_bootstrap):
    fixture = signed_bootstrap
    installer = fixture.installer
    local_git(fixture, "config", "filter.synthetic.clean", "touch filter-ran; cat")
    local_git(fixture, "config", "filter.synthetic.required", "true")
    attrs = installer.repo / ".gitattributes"
    attrs.write_text("scripts/backup.sh filter=synthetic\n")
    path = installer.repo / "scripts/backup.sh"
    path.write_bytes(path.read_bytes() + b"\n# Synthetic worktree edit.\n")
    result = invoke(fixture, TAG, "--expect-commit", fixture.second, target=installer.repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "scripts/backup.sh" in result.stderr
    assert "Worktree verification failed" in result.stderr
    assert not (installer.repo / "filter-ran").exists()


@pytest.mark.parametrize("branch", ["main", "fixture-branch"])
def test_signed_install_rejects_a_branch_before_clone(signed_bootstrap, branch):
    fixture = signed_bootstrap
    before = outside_clone(fixture)
    result = invoke(fixture, branch, "--verify-tag")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tag" in result.stderr and branch in result.stderr
    assert not [args for args in fixture.installer.calls("git") if "clone" in args]
    assert outside_clone(fixture) == before


@pytest.mark.parametrize("bad", ["", "ssh-rsa Zm9v", "ssh-ed25519 Zm9v", "comment", "newline"])
def test_invalid_signer_key_is_rejected_before_clone(signed_bootstrap, bad):
    fixture = signed_bootstrap
    value = {"comment": fixture.public + " fixture", "newline": fixture.public + "\n"}.get(bad, bad)
    result = invoke(fixture, TAG, "--signer-key", value)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "without a comment" in result.stderr
    assert not fixture.installer.calls("git")
    assert not fixture.target.parent.exists()


def test_cli_pin_replaces_environment_pin(signed_bootstrap):
    fixture = signed_bootstrap
    env = fixture.installer.env
    env["HEALTHOS_SIGNER_KEY"] = fixture.public
    result = invoke(fixture, TAG, "--signer-key", fixture.other)
    assert result.returncode == 1, result.stdout + result.stderr
    assert fingerprint(fixture.other) in result.stderr
    result = invoke(fixture, OTHER, "--signer-key", fixture.other)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (fixture.target / ".env").exists()
    result = invoke(fixture, TAG, target=fixture.installer.root / "env-pinned")
    assert result.returncode == 0, result.stdout + result.stderr


def test_verification_ignores_global_signers_and_verifier(signed_bootstrap):
    fixture = signed_bootstrap
    external = fixture.installer.root / "global-signers"
    external.write_text(SIGNERS + fixture.other + "\n")
    with fixture.config.open("a", encoding="utf-8") as config:
        config.write(
            "\n[gpg]\n\tformat = unsupported-fixture-format\n"
            f'\n[gpg "ssh"]\n\tallowedSignersFile = {external.as_posix()}\n'
            "\tprogram = missing-fixture-keygen\n"
            f"\trevocationFile = {external.as_posix()}\n"
        )
    result = invoke(fixture, OTHER, "--signer-key", fixture.public)
    assert result.returncode == 1, result.stdout + result.stderr
    result = invoke(fixture, TAG, "--signer-key", fixture.public)
    assert result.returncode == 0, result.stdout + result.stderr


def test_dry_run_reports_embedded_fingerprint_without_cloning(signed_bootstrap):
    fixture = signed_bootstrap
    public = (ROOT / "deploy/release-signers").read_text().removeprefix(SIGNERS).strip()
    result = invoke(fixture, TAG, "--verify-tag", "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"would verify tag {TAG} with {fingerprint(public)}" in result.stdout
    assert "Content was not verified" not in result.stdout
    assert not fixture.target.parent.exists()
    assert not [args for args in fixture.installer.calls("git") if "clone" in args]
    result = invoke(fixture, TAG, "--verify-tag")
    assert result.returncode == 1, result.stdout + result.stderr
    assert fingerprint(public) in result.stderr
    assert not fixture.target.parent.exists()


def test_old_git_fails_before_clone(signed_bootstrap):
    fixture = signed_bootstrap
    fixture.installer.env["FIXTURE_OLD_GIT"] = "1"
    result = invoke(fixture, TAG, "--signer-key", fixture.public)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Git 2.34 or newer required" in result.stderr
    assert fingerprint(fixture.public) in result.stderr
    assert not [args for args in fixture.installer.calls("git") if "clone" in args]
