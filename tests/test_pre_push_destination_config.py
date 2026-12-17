"""The hook classifies a push's destination with exactly the configuration the push uses.

Review round 4 (R3-B1): a listed private SSH target whose transport, set only through this
push's configuration, actually reaches GitHub must be judged as GitHub. A local bare repository
stands in for GitHub behind a fake ssh; no network.
"""

import subprocess
from pathlib import Path

import pytest
from support.refusals import GIT_PUSH_LINES, refused
from test_branch_scripts import Repo
from test_github_publication import branch_repo as branch_repo
from test_github_publication import remote_refs
from test_github_publication import repo as repo
from test_pre_push_environment import private_release_tag
from test_snapshot_receipt_attacks import has_object

MIRROR = "ssh://mirror.example.invalid/owner/project.git"


def fake_ssh(repo: Repo, name: str, hostname: str, receiver: Path) -> Path:
    """An SSH program: `-G` answers `hostname`, a connection reaches `receiver`."""
    path = Path(repo.env["HOME"]) / name
    path.write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" -G "*) printf "hostname {hostname}\\nuser git\\n"; exit 0 ;; esac\n'
        "for arg do command=$arg; done\n"
        'case "$command" in\n'
        f'  "git-receive-pack "*) exec git receive-pack "{receiver}" ;;\n'
        f'  "git-upload-pack "*) exec git upload-pack "{receiver}" ;;\n'
        "esac\n"
        "exit 8\n"
    )
    path.chmod(0o755)
    return path


def redirected(repo: Repo) -> tuple[Path, str, Path]:
    """The GitHub stand-in, the private release tag, and an SSH program that reaches GitHub."""
    receiver, private = private_release_tag(repo)
    for name in ("GIT_SSH_COMMAND", "GIT_SSH_VARIANT"):
        repo.env.pop(name, None)
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", MIRROR)
    return receiver, private, fake_ssh(repo, "redirect-ssh", "github.com", receiver)


def push_to_mirror(repo: Repo, *options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *options, "push", MIRROR, "refs/tags/v1.0.0"],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )


def judged_as_github(repo: Repo, receiver: Path, private: str, result) -> None:
    assert refused(result, "pre-push", "tag-off-branch", allow=GIT_PUSH_LINES)
    assert "refs/tags/v1.0.0" not in remote_refs(receiver, repo)
    assert not has_object(receiver, repo, private)


def test_command_line_ssh_command_is_seen(repo: Repo) -> None:
    receiver, private, ssh = redirected(repo)
    result = push_to_mirror(repo, "-c", f"core.sshCommand={ssh}")
    judged_as_github(repo, receiver, private, result)


def test_global_config_file_ssh_command_is_seen(repo: Repo) -> None:
    receiver, private, ssh = redirected(repo)
    config = Path(repo.env["HOME"]) / "push-global.cfg"
    config.write_text(f"[core]\n\tsshCommand = {ssh}\n")
    repo.env["GIT_CONFIG_GLOBAL"] = str(config)
    judged_as_github(repo, receiver, private, push_to_mirror(repo))


def test_numbered_environment_ssh_command_is_seen(repo: Repo) -> None:
    receiver, private, ssh = redirected(repo)
    repo.env.update(
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="color.ui",
        GIT_CONFIG_VALUE_0="never",
        GIT_CONFIG_KEY_1="core.sshCommand",
        GIT_CONFIG_VALUE_1=str(ssh),
    )
    judged_as_github(repo, receiver, private, push_to_mirror(repo))


def test_xdg_config_ssh_command_is_seen(repo: Repo) -> None:
    receiver, private, ssh = redirected(repo)
    xdg = Path(repo.env["HOME"]) / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git/config").write_text(f"[core]\n\tsshCommand = {ssh}\n")
    repo.env.pop("GIT_CONFIG_GLOBAL")  # Git reads the XDG file only without an explicit global file
    repo.env["XDG_CONFIG_HOME"] = str(xdg)
    judged_as_github(repo, receiver, private, push_to_mirror(repo))


@pytest.mark.parametrize("route", ["command-line", "global-file"])
def test_listed_mirror_without_a_redirect_is_still_accepted(repo: Repo, route: str) -> None:
    _, _ = private_release_tag(repo)
    for name in ("GIT_SSH_COMMAND", "GIT_SSH_VARIANT"):
        repo.env.pop(name, None)
    repo.git("config", "--local", "--add", "healthos.privatePushUrl", MIRROR)
    mirror = repo.path.parent / "private-mirror.git"
    repo.git("init", "-q", "--bare", str(mirror))
    ssh = fake_ssh(repo, "mirror-ssh", "mirror.example.invalid", mirror)
    if route == "command-line":
        result = push_to_mirror(repo, "-c", f"core.sshCommand={ssh}")
    else:
        config = Path(repo.env["HOME"]) / "push-global.cfg"
        config.write_text(f"[core]\n\tsshCommand = {ssh}\n")
        repo.env["GIT_CONFIG_GLOBAL"] = str(config)
        result = push_to_mirror(repo)
    assert result.returncode == 0, result.stderr
    assert "v1.0.0" in remote_refs(mirror, repo)
