"""Offline authoring commands. Project checks never import the candidate plugin."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from app.core.plugin_manifest import read_index, read_manifest
from app.core.plugin_manifest import runtime_packages as installed_packages
from app.core.plugin_paths import (
    PLUGIN_ID,
    frontend_assets,
    migration_inventory,
    pinned_project,
    read_project_file,
    read_regular_file,
    relative_path,
    repository_coordinates,
)
from app.core.plugin_types import DEFAULT_BUDGETS, Manifest, RegistryIndex
from app.core.plugin_validation import INDEX_BYTES, MANIFEST_BYTES, PluginValidationError

from .plugin_author_template import project_files

REGISTRY_ISSUES = "https://github.com/M3rgen/healthos-plugins/issues/new"


class AuthoringError(ValueError):
    """Reason codes for CLI and developer UI, free of local paths and settings."""


def runtime_packages() -> dict[str, str]:
    return installed_packages()


def check_project(path: Path) -> Manifest:
    try:
        with pinned_project(path) as root:
            raw = read_project_file(root, "healthos-plugin.toml", MANIFEST_BYTES)
            return read_manifest(
                raw, root=root, deadline=time.monotonic() + DEFAULT_BUDGETS.code_extract_seconds
            )
    except PluginValidationError as exc:
        raise AuthoringError(str(exc)) from None
    except (OSError, ValueError, TypeError):
        raise AuthoringError("project_invalid") from None


def check_index(path: Path) -> RegistryIndex:
    try:
        return read_index(read_regular_file(path, INDEX_BYTES))
    except PluginValidationError as exc:
        raise AuthoringError(str(exc)) from None
    except (OSError, ValueError, TypeError):
        raise AuthoringError("catalog_invalid") from None


def git(root: Path, *args: str, read_checkout_config: bool = False) -> bytes:
    # Only the read-only Git config query for core.autocrlf uses desktop preferences.
    env = {
        "PATH": os.defpath,
        "LANG": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
    }
    if read_checkout_config:
        del env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]
        for key in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            if key in os.environ:
                env[key] = os.environ[key]
    try:
        return subprocess.run(
            [
                "git",
                "--no-pager",
                "--no-replace-objects",
                "--no-optional-locks",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(root),
                *args,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise AuthoringError("git_check_failed") from None


def new_project(plugin_id: str, destination: Path, *, repository: str | None = None) -> Path:
    if PLUGIN_ID.fullmatch(plugin_id) is None:
        raise AuthoringError("invalid_plugin_id")
    owner, name = plugin_id.split(".")
    repository = (
        repository if repository is not None else f"https://github.com/{owner}/healthos-{name}"
    )
    try:
        repository_coordinates(repository)
        if destination.is_symlink() or (
            destination.exists() and (not destination.is_dir() or any(destination.iterdir()))
        ):
            raise AuthoringError("destination_not_empty")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".healthos-author-", dir=destination.parent
        ) as work:
            project = Path(work) / "project"
            project.mkdir()
            for filename, content in project_files(plugin_id, repository).items():
                target = project / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            check_project(project)
            git(project, "init", "--quiet", "--template=", "--initial-branch=main")
            git(project, "remote", "add", "origin", repository)
            git(project, "add", "--", ".")
            git(
                project,
                "-c",
                "user.name=HealthOS Starter",
                "-c",
                "user.email=healthos-starter",
                "commit",
                "--quiet",
                "--no-gpg-sign",
                "-m",
                "Initial API-1 plugin template",
            )
            git(project, "tag", "v0.1.0")
            project.rename(destination)
    except PluginValidationError as exc:
        raise AuthoringError(str(exc)) from None
    except OSError:
        raise AuthoringError("destination_unavailable") from None
    return destination


def public_origin(raw: bytes) -> tuple[str, str]:
    value = raw.decode("utf-8").rstrip("\n")
    if value.startswith("git@github.com:"):
        value = "https://github.com/" + value.removeprefix("git@github.com:")
    if value.startswith("ssh://git@github.com/"):
        value = "https://github.com/" + value.removeprefix("ssh://git@github.com/")
    owner, name = repository_coordinates(value.removesuffix(".git"))
    return owner.casefold(), name.casefold()


def blob_matches(data: bytes, digest: bytes) -> bool:
    hasher = hashlib.new("sha1" if len(digest) == 40 else "sha256", usedforsecurity=False)
    hasher.update(f"blob {len(data)}\0".encode())
    hasher.update(data)
    return hasher.hexdigest().encode() == digest


def check_eol_conversions(path: Path, names: set[str]) -> None:
    # Classify all text files once. This built-in query does not invoke checkout filters.
    setting = (
        git(
            path,
            "config",
            "--no-includes",
            "--default=false",
            "--get",
            "core.autocrlf",
            read_checkout_config=True,
        )
        .strip()
        .lower()
    )
    autocrlf = setting in {b"true", b"input", b"yes", b"on", b"1"}
    for row in git(path, "ls-files", "--cached", "--eol", "-z").split(b"\0"):
        if not row:
            continue
        info, name = row.split(b"\t", 1)
        index, work, attributes = info.strip().split(maxsplit=2)
        rule = attributes.removeprefix(b"attr/").split()
        if (
            index == b"i/lf"
            and work in {b"w/crlf", b"w/mixed"}
            and b"-text" not in rule
            and (autocrlf or rule)
        ):
            names.discard(name.decode())
    if names:
        raise AuthoringError("working_tree_dirty")


def check_clean(path: Path, root: int, head: str, manifest: Manifest) -> None:
    # Compare committed blobs directly. Git checkout filters and diff tools have
    # no role in verifying an exact release tree and must never run during Share.
    git(path, "diff-index", "--quiet", "--cached", "--no-ext-diff", "--no-textconv", head, "--")
    if git(
        path,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--directory",
        "--no-empty-directory",
        "-z",
    ):
        raise AuthoringError("working_tree_dirty")
    entries = git(path, "ls-tree", "-rz", "--full-tree", head).split(b"\0")
    if len(entries) - 1 > DEFAULT_BUDGETS.code_entries:
        raise AuthoringError("release_tree_limit")
    normalized = set()
    total = 0
    tracked = set()
    for record in entries[:-1]:
        header, raw_name = record.split(b"\t", 1)
        mode, kind, digest = header.split()
        name = str(relative_path(raw_name.decode()))
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise AuthoringError("release_tree_invalid")
        data = read_project_file(root, name, DEFAULT_BUDGETS.code_file_bytes)
        total += len(data)
        if total > DEFAULT_BUDGETS.code_uncompressed_bytes:
            raise AuthoringError("release_tree_limit")
        executable = bool(os.stat(name, dir_fd=root, follow_symlinks=False).st_mode & stat.S_IXUSR)
        if not blob_matches(data, digest):
            if b"\r\n" not in data or not blob_matches(data.replace(b"\r\n", b"\n"), digest):
                raise AuthoringError("working_tree_dirty")
            normalized.add(name)
        if executable != (mode == b"100755"):
            raise AuthoringError("working_tree_dirty")
        tracked.add(name)

    if normalized:
        check_eol_conversions(path, normalized)
    required = {"LICENSE", "PROVENANCE.md", "README.md", "healthos-plugin.toml"}
    if frontend := manifest.get("frontend"):
        required.update(
            frontend_assets(frontend), (frontend["strings"]["en"], frontend["strings"]["tr"])
        )
    required.update(
        entry["path"] for entry in migration_inventory(root, manifest.get("migrations"))
    )
    module = manifest["entrypoint"].split(":")[0].replace(".", "/")
    if not required <= tracked or not {module + ".py", module + "/__init__.py"} & tracked:
        raise AuthoringError("required_file_not_committed")


def verified_share_manifest(path: Path, *, tag: str) -> Manifest:
    """Read a clean checkout whose public origin and tag match the local release."""
    try:
        with pinned_project(path) as root:
            manifest = read_manifest(
                read_project_file(root, "healthos-plugin.toml", MANIFEST_BYTES),
                root=root,
                deadline=time.monotonic() + DEFAULT_BUDGETS.code_extract_seconds,
            )
            if tag != "v" + manifest["version"]:
                raise AuthoringError("tag_version_mismatch")
            if (
                git(path, "rev-parse", "--show-prefix").strip()
                or git(path, "rev-parse", "--is-inside-work-tree").strip() != b"true"
            ):
                raise AuthoringError("repository_root_required")
            head = git(path, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
            if (
                git(path, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").decode().strip()
                != head
            ):
                raise AuthoringError("tag_commit_mismatch")
            origin = public_origin(git(path, "config", "--get-all", "remote.origin.url"))
            if origin != tuple(
                x.casefold() for x in repository_coordinates(manifest["repository"])
            ):
                raise AuthoringError("repository_mismatch")
            check_clean(path, root, head, manifest)
        return manifest
    except AuthoringError:
        raise
    except PluginValidationError as exc:
        raise AuthoringError(str(exc)) from None
    except (ValueError, OSError):
        raise AuthoringError("release_invalid") from None


def share_project(path: Path, *, tag: str) -> str:
    manifest = verified_share_manifest(path, tag=tag)
    fields = {
        "template": "share.yml",
        "plugin_id": manifest["id"],
        "repository": manifest["repository"],
        "tag": tag,
        "version": manifest["version"],
    }
    return REGISTRY_ISSUES + "?" + urlencode(fields)
