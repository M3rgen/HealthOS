"""Offline authoring checks refuse unreadable inputs and unsupported release trees."""

import json
import os

import pytest
from test_plugin_authoring import command

from app.cli.plugin_authoring import (
    AuthoringError,
    check_index,
    check_project,
    new_project,
    public_origin,
    share_project,
)


def commit_all(root, message="change"):
    command(root, "add", "-A")
    command(
        root,
        "-c",
        "user.name=Demo",
        "-c",
        "user.email=healthos-demo",
        "commit",
        "--quiet",
        "--no-gpg-sign",
        "-m",
        message,
    )
    command(root, "tag", "-f", "v0.1.0")


def test_missing_project_is_invalid_without_path_details(tmp_path):
    missing = tmp_path / "absent-project"
    with pytest.raises(AuthoringError) as failure:
        check_project(missing)
    assert str(missing) not in str(failure.value)


def test_unreadable_or_malformed_catalog_index_has_a_reason_code(tmp_path):
    with pytest.raises(AuthoringError, match="^catalog_invalid$"):
        check_index(tmp_path / "absent.json")
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"schema_version": 1}))
    with pytest.raises(AuthoringError) as failure:
        check_index(index)
    assert str(failure.value) and str(tmp_path) not in str(failure.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"https://github.com/Acme/Example\n", ("acme", "example")),
        (b"git@github.com:Acme/Example.git\n", ("acme", "example")),
        (b"ssh://git@github.com/Acme/Example.git\n", ("acme", "example")),
    ],
)
def test_public_origin_accepts_equivalent_github_remotes(raw, expected):
    assert public_origin(raw) == expected


def test_destination_under_a_file_is_unavailable(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_bytes(b"x")
    with pytest.raises(AuthoringError, match="^destination_unavailable$"):
        new_project("owner.daily", blocker / "project")
    assert blocker.read_bytes() == b"x"


def test_share_refuses_committed_symbolic_link(tmp_path):
    root = new_project("owner.daily", tmp_path / "repo")
    os.symlink("README.md", root / "alias.md")
    commit_all(root, "link")
    with pytest.raises(AuthoringError, match="^release_tree_invalid$"):
        share_project(root, tag="v0.1.0")


def test_share_refuses_release_over_entry_budget(tmp_path, monkeypatch):
    from dataclasses import replace

    from app.cli import plugin_authoring

    root = new_project("owner.daily", tmp_path / "repo")
    monkeypatch.setattr(
        plugin_authoring,
        "DEFAULT_BUDGETS",
        replace(plugin_authoring.DEFAULT_BUDGETS, code_entries=2),
    )
    with pytest.raises(AuthoringError, match="^release_tree_limit$"):
        share_project(root, tag="v0.1.0")


def test_share_refuses_release_over_byte_budget(tmp_path, monkeypatch):
    from dataclasses import replace

    from app.cli import plugin_authoring

    root = new_project("owner.daily", tmp_path / "repo")
    monkeypatch.setattr(
        plugin_authoring,
        "DEFAULT_BUDGETS",
        replace(plugin_authoring.DEFAULT_BUDGETS, code_uncompressed_bytes=8),
    )
    with pytest.raises(AuthoringError, match="^release_tree_limit$"):
        share_project(root, tag="v0.1.0")


def test_share_requires_repository_root(tmp_path):
    outer = new_project("owner.daily", tmp_path / "repo")
    inner = new_project("owner.inner", tmp_path / "inner")
    nested = outer / "nested"
    inner.rename(nested)
    (nested / ".git").rename(tmp_path / "inner-git")
    with pytest.raises(AuthoringError, match="^repository_root_required$"):
        share_project(nested, tag="v0.1.0")
