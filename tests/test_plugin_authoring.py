import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app.cli.plugin_authoring import (
    AuthoringError,
    check_index,
    check_project,
    new_project,
    runtime_packages,
    share_project,
)

ROOT = Path(__file__).resolve().parents[1]


def command(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_tagged_project_checks_and_issue_form_has_exact_public_fields(tmp_path):
    project = new_project(
        "owner.daily",
        tmp_path / "local-private-project",
        repository="https://github.com/Acme/example",
    )
    manifest = check_project(project)
    assert manifest["id"] == "owner.daily" and manifest["version"] == "0.1.0"
    assert command(project, "rev-parse", "HEAD") == command(
        project, "rev-parse", "refs/tags/v0.1.0"
    )
    assert command(project, "status", "--porcelain") == ""
    url = share_project(project, tag="v0.1.0")
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "github.com",
        "/M3rgen/healthos-plugins/issues/new",
    )
    assert parse_qs(parts.query) == {
        "template": ["share.yml"],
        "plugin_id": ["owner.daily"],
        "repository": ["https://github.com/Acme/example"],
        "tag": ["v0.1.0"],
        "version": ["0.1.0"],
    }
    assert str(tmp_path) not in url
    command(project, "remote", "set-url", "origin", "git@github.com:Acme/example.git")
    assert share_project(project, tag="v0.1.0") == url


@pytest.mark.parametrize(
    "change",
    [
        "untracked",
        "modified",
        "staged",
        "wrong_tag",
        "wrong_origin",
        "tag_behind",
        "missing_manifest",
        "dirty_mode",
    ],
)
def test_share_needs_exact_local_worktree_and_public_identity(tmp_path, change):
    root = new_project("owner.daily", tmp_path / "repo")
    tag = "v0.1.0"
    if change == "untracked":
        (root / "new-file").touch()
    elif change in {"modified", "staged"}:
        (root / "README.md").write_text("locally changed")
        if change == "staged":
            command(root, "add", "README.md")
    elif change == "wrong_tag":
        tag = "v0.2.0"
    elif change == "wrong_origin":
        command(root, "remote", "set-url", "origin", "https://github.com/other/account")
    elif change == "tag_behind":
        command(
            root,
            "-c",
            "user.name=Demo",
            "-c",
            "user.email=healthos-demo",
            "commit",
            "--allow-empty",
            "-m",
            "next",
        )
    elif change == "missing_manifest":
        (root / "healthos-plugin.toml").unlink()
    else:
        (root / "README.md").chmod(0o755)
    with pytest.raises(AuthoringError) as exc:
        share_project(root, tag=tag)
    assert str(root) not in str(exc.value) and "locally changed" not in str(exc.value)


def test_nonexecuting_file_checks_index_and_exact_inventory(tmp_path):
    root = new_project("owner.daily", tmp_path / "repo")
    project = check_project(root)
    module = project["entrypoint"].partition(":")[0]
    marker = tmp_path / "unrequested"
    (root / module / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    assert check_project(root) == project and not marker.exists()
    (root / "locales/tr.json").write_text('{"other":"tr"}')
    with pytest.raises(AuthoringError):
        check_project(root)
    index = ROOT / "docs/plugins/examples/registry-index.json"
    assert check_index(index)["generation"] == json.loads(index.read_bytes())["generation"]
    inventory = runtime_packages()
    assert {"sqlalchemy", "typer"} <= inventory.keys() and "pytest" not in inventory


def test_destination_and_repository_are_validated_before_writing(tmp_path):
    path = tmp_path / "existing"
    path.mkdir()
    important = path / "owner-file"
    important.write_bytes(b"preserve")
    with pytest.raises(AuthoringError, match="destination_not_empty"):
        new_project("owner.daily", path)
    for invalid in ("owner", "Not.legal"):
        with pytest.raises(AuthoringError, match="invalid_plugin_id"):
            new_project(invalid, tmp_path / "not-created")
    with pytest.raises(AuthoringError):
        new_project("owner.daily", tmp_path / "not-created", repository="file:///not-public")
    assert important.read_bytes() == b"preserve" and not (tmp_path / "not-created").exists()


@pytest.mark.parametrize(
    "filename", ["LICENSE", "locales/tr.json", "plugin_owner__daily/__init__.py"]
)
def test_share_requires_declared_content_in_tagged_commit(tmp_path, filename):
    project = new_project("owner.daily", tmp_path / "project")
    command(project, "rm", "--cached", filename)
    with (project / ".gitignore").open("a") as output:
        output.write("\n" + filename + "\n")
    command(project, "add", ".gitignore")
    command(
        project,
        "-c",
        "user.name=Demo",
        "-c",
        "user.email=healthos-demo",
        "commit",
        "-qm",
        "Adjust release inventory",
    )
    command(project, "tag", "-f", "v0.1.0")
    assert check_project(project)["id"] == "owner.daily"
    with pytest.raises(AuthoringError, match="required_file_not_committed"):
        share_project(project, tag="v0.1.0")


def test_share_checks_builtin_git_text_conversion_against_tag(tmp_path, monkeypatch):
    source = new_project("owner.daily", tmp_path / "source")
    project = tmp_path / "project"
    command(tmp_path, "clone", "--config", "core.autocrlf=true", str(source), str(project))
    command(project, "remote", "set-url", "origin", check_project(project)["repository"])
    assert b"\r\n" in (project / "README.md").read_bytes()
    assert command(project, "status", "--porcelain") == ""
    assert "v0.1.0" in share_project(project, tag="v0.1.0")
    user_config = tmp_path / "gitconfig"
    command(tmp_path, "config", "--file", str(user_config), "core.autocrlf", "true")
    command(project, "config", "--unset", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user_config))
    assert "v0.1.0" in share_project(project, tag="v0.1.0")
    command(project, "config", "core.autocrlf", "false")
    with pytest.raises(AuthoringError, match="working_tree_dirty"):
        share_project(project, tag="v0.1.0")
