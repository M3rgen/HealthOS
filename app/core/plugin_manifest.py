"""Shared non-executing manifest/index checker for host, CLI and registry."""

import importlib.metadata
import importlib.resources
import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TypedDict, Unpack, cast

from app.core.plugin_paths import (
    check_deadline,
    check_entrypoint,
    check_frontend,
    migration_inventory,
    pinned_project,
    read_project_file,
    relative_path,
    repository_coordinates,
    unique_names,
    validate_frontend_descriptor,
    validate_hostname,
)
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ConfigurationRequirements,
    Manifest,
    RegistryEntry,
    RegistryIndex,
    Release,
)
from app.core.plugin_validation import (
    INDEX_BYTES,
    bounded_value,
    decode_document,
    fail,
    json_equal,
    matches_type,
    settings_json_values,
    utc_timestamp,
    validate_schema,
)
from app.core.plugin_versions import PluginVersion, validate_compatibility
from app.core.receiver_endpoints import CORE_RECEIVER_PATHS

CHECKER_VERSION = "3"
# Filled from the frozen runtime dependency graph, including selected runtime extras.
RUNTIME_DISTRIBUTIONS: tuple[str, ...] = (
    "alembic",
    "annotated-doc",
    "annotated-types",
    "anyio",
    "apscheduler",
    "asyncpg",
    "certifi",
    "cffi",
    "click",
    "colorama",
    "cryptography",
    "fastapi",
    "greenlet",
    "h11",
    "httpcore",
    "httptools",
    "httpx",
    "idna",
    "mako",
    "markdown-it-py",
    "markupsafe",
    "mdurl",
    "opentelemetry-api",
    "psycopg",
    "psycopg-binary",
    "pycparser",
    "pydantic",
    "pydantic-core",
    "pydantic-settings",
    "pygments",
    "python-dotenv",
    "python-json-logger",
    "pyyaml",
    "rich",
    "shellingham",
    "sqlalchemy",
    "starlette",
    "typer",
    "typing-extensions",
    "typing-inspection",
    "tzdata",
    "tzlocal",
    "uvicorn",
    "uvloop",
    "watchfiles",
    "websockets",
)


def runtime_packages() -> dict[str, str]:
    """Exact running versions; developer-only distributions are never advertised."""
    packaged = importlib.resources.files("app.core").joinpath("runtime-packages.json")
    if packaged.is_file():
        return json.loads(packaged.read_bytes())
    result = {}
    for name in RUNTIME_DISTRIBUTIONS:
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue  # Platform-conditional dependencies need not be installed.
    return result


def canonical_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def schema_document(kind: str) -> dict:
    filename = {"manifest": "manifest.schema.json", "index": "registry-index.schema.json"}[kind]
    packaged = importlib.resources.files("app.core").joinpath(filename)
    path = Path(__file__).resolve().parents[2] / "docs" / "plugins" / filename
    return json.loads(packaged.read_bytes() if packaged.is_file() else path.read_bytes())


def check_shape(value: object, kind: str, *, entry: bool = False) -> None:
    schema = schema_document(kind)
    validate_schema(value, schema["$defs"]["entry"] if entry else schema, schema)


def setting_value(value: object, field: dict) -> None:
    if not matches_type(value, field["type"]):
        fail("setting_value_type")
    if "enum" in field and not any(json_equal(value, item) for item in field["enum"]):
        fail("setting_value_enum")
    validate_schema(
        value,
        {
            key: field[key]
            for key in (
                "type",
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
            )
            if key in field
        },
    )


def validate_settings_schema(schema: dict) -> None:
    properties = schema["properties"]
    if set(schema.get("required", [])) - properties.keys():
        fail("unknown_required_setting")
    for field in properties.values():
        numeric = field["type"] in {"integer", "number"}
        if ({"minimum", "maximum"} & field.keys()) and not numeric:
            fail("numeric_keyword_type")
        if ({"minLength", "maxLength"} & field.keys()) and field["type"] != "string":
            fail("length_keyword_type")
        for low, high in (("minimum", "maximum"), ("minLength", "maxLength")):
            if low in field and high in field and field[low] > field[high]:
                fail("setting_bounds_order")
        for value in field.get("enum", []):
            setting_value(value, {key: val for key, val in field.items() if key != "enum"})
        if "default" in field:
            setting_value(field["default"], field)


def validate_settings(schema: dict, values: Mapping[str, object]) -> dict:
    """Apply validated defaults, then required checks; never accept unknown keys."""
    bounded_value(schema)
    bounded_value(dict(values))
    validate_settings_schema(schema)
    properties = schema["properties"]
    if values.keys() - properties.keys():
        fail("unknown_setting")
    result = {key: field["default"] for key, field in properties.items() if "default" in field}
    result.update(values)
    if set(schema.get("required", [])) - result.keys():
        fail("missing_required_setting")
    for key, value in result.items():
        setting_value(value, properties[key])
    return settings_json_values(result)


def configuration_requirements(
    manifest: Mapping,
    settings: Mapping[str, object],
    present_secrets: Sequence[str],
) -> ConfigurationRequirements:
    schema = manifest.get("settings_schema", {"properties": {}})
    missing_settings = tuple(
        sorted(
            key
            for key in schema.get("required", [])
            if key not in settings and "default" not in schema["properties"][key]
        )
    )
    missing_secrets = tuple(
        sorted(
            secret["name"]
            for secret in manifest.get("secrets", [])
            if secret.get("required_for_activation", False)
            and secret["name"] not in present_secrets
        )
    )
    return ConfigurationRequirements(missing_settings, missing_secrets)


def validate_public_receivers(
    manifest: Mapping, *, receiver_owners: Mapping[str, str] | None = None
) -> None:
    """Host supplies retained path ownership, including disabled/removed installations."""
    receivers = manifest.get("public_receivers", [])
    if not receivers:
        return
    if "webhooks" not in manifest["extensions"] or not manifest["permissions"]["secrets"]:
        fail("receiver_permissions")
    secrets = {item["name"]: item for item in manifest.get("secrets", [])}
    for key in ("handler", "secret", "path"):
        values = [item[key] for item in receivers]
        if len(set(values)) != len(values):
            fail("receiver_collision")
    owners = receiver_owners or {}
    for receiver in receivers:
        for key, pattern in (
            ("handler", r"[a-z][a-z0-9_]{0,47}"),
            ("secret", r"[a-z][a-z0-9_]{0,47}"),
            ("path", r"/webhooks/[a-z][a-z0-9-]{0,62}"),
        ):
            if re.fullmatch(pattern, receiver[key]) is None:
                fail("invalid_receiver_" + key)
        path = receiver["path"]
        if path in CORE_RECEIVER_PATHS:
            fail("reserved_receiver_path")
        if path in owners and owners[path] != manifest["id"]:
            fail("receiver_owner_mismatch")
        secret = secrets.get(receiver["secret"])
        if secret is None or secret["min_length"] < 32:
            fail("receiver_secret")


def validate_read_source(manifest: Mapping) -> None:
    source = manifest.get("read_source")
    if source is None:
        return
    if not manifest["permissions"]["secrets"] or not {"routes", "umay_tools"}.intersection(
        manifest["extensions"]
    ):
        fail("read_source_permissions")
    secret = next(
        (item for item in manifest.get("secrets", []) if item["name"] == source["secret"]), None
    )
    if (
        secret is None
        or secret.get("required_for_activation", False)
        or any(item["secret"] == source["secret"] for item in manifest.get("public_receivers", []))
    ):
        fail("read_source_secret")


class ManifestConstraints(TypedDict, total=False):
    """Typed optional ownership and deadline constraints shared by both entry points."""

    receiver_owners: Mapping[str, str] | None
    deadline: float | None


def validate_manifest(
    value: object,
    *,
    root: Path | int | None = None,
    packages: Mapping[str, str] | None = None,
    release: Mapping | None = None,
    plugin_id: str | None = None,
    **constraints: Unpack[ManifestConstraints],
) -> Manifest:
    bounded_value(value)
    return manifest_semantics(
        value, root=root, packages=packages, release=release, plugin_id=plugin_id, **constraints
    )


def manifest_semantics(
    value: object,
    *,
    root: Path | int | None = None,
    packages: Mapping[str, str] | None = None,
    release: Mapping | None = None,
    plugin_id: str | None = None,
    **constraints: Unpack[ManifestConstraints],
) -> Manifest:
    if constraints.keys() - ManifestConstraints.__annotations__.keys():
        raise TypeError("unknown_manifest_constraint")
    check_deadline(constraints.get("deadline"))
    check_shape(value, "manifest")
    manifest = dict(cast(dict, value))
    if "public_receivers" in manifest:
        manifest["public_receivers"] = [
            {
                **receiver,
                **{key: int(receiver[key]) for key in ("max_body_bytes", "requests_per_minute")},
            }
            for receiver in manifest["public_receivers"]
        ]
    unique_names([manifest["id"]])
    if manifest["id"] == "m3rgen.apple":
        fail("reserved_plugin_id")
    PluginVersion.parse(manifest["version"])
    validate_compatibility(manifest["compatibility"])
    repository_coordinates(manifest["repository"])
    if plugin_id is not None and manifest["id"] != plugin_id:
        fail("manifest_identity_mismatch")
    for host in manifest["permissions"]["outbound_hosts"]:
        validate_hostname(host)
    schema = manifest.get("settings_schema")
    if schema is not None:
        validate_settings_schema(schema)
        manifest["settings_schema"] = settings_json_values(schema)
    secrets = manifest.get("secrets", [])
    secret_names = [item["name"] for item in secrets]
    if len(set(secret_names)) != len(secret_names):
        fail("duplicate_secret")
    if set(secret_names) & set((schema or {}).get("properties", {})):
        fail("setting_secret_collision")
    if secrets and not manifest["permissions"]["secrets"]:
        fail("undeclared_secrets")
    validate_public_receivers(manifest, receiver_owners=constraints.get("receiver_owners"))
    validate_read_source(manifest)
    requirements = [canonical_package(x) for x in manifest.get("requires_packages", [])]
    if len(set(requirements)) != len(requirements):
        fail("duplicate_package")
    inventory = runtime_packages() if packages is None else packages
    if set(requirements) - {canonical_package(x) for x in inventory}:
        fail("unavailable_runtime_package")
    if "frontend" in manifest:
        validate_frontend_descriptor(manifest["frontend"])
    if "migrations" in manifest:
        relative_path(manifest["migrations"]["directory"])
    if release is not None:
        check_manifest_release(manifest, release)
    if root is not None:
        with pinned_project(root) as directory:
            check_project(directory, manifest, release, deadline=constraints.get("deadline"))
    return cast(Manifest, manifest)


def check_manifest_release(manifest: dict, release: Mapping) -> None:
    for key in ("version", "compatibility"):
        if release[key] != manifest[key]:
            fail("manifest_release_mismatch")
    if release["publisher"]["repository"] != manifest["repository"]:
        fail("manifest_publisher_mismatch")
    if release["tag"] != "v" + manifest["version"]:
        fail("manifest_tag_mismatch")
    migrations = manifest.get("migrations")
    files = release["migrations"]
    if bool(files) != (migrations is not None):
        fail("manifest_migration_mismatch")
    if migrations is not None:
        directory = relative_path(migrations["directory"])
        paths = migration_paths(files)
        if any(directory not in relative_path(path).parents for path in paths):
            fail("migration_directory_mismatch")


def read_manifest(
    raw: bytes,
    *,
    format: str = "toml",
    root: Path | int | None = None,
    packages: Mapping[str, str] | None = None,
    release: Mapping | None = None,
    plugin_id: str | None = None,
    **constraints: Unpack[ManifestConstraints],
) -> Manifest:
    return manifest_semantics(
        decode_document(raw, format=format, deadline=constraints.get("deadline")),
        root=root,
        packages=packages,
        release=release,
        plugin_id=plugin_id,
        **constraints,
    )


def check_project(
    root: Path | int,
    manifest: dict,
    release: Mapping | None = None,
    *,
    deadline: float | None = None,
) -> None:
    for name in ("LICENSE", "README.md", "PROVENANCE.md", "healthos-plugin.toml"):
        check_deadline(deadline)
        read_project_file(root, name, DEFAULT_BUDGETS.code_file_bytes)
    top_package = manifest["entrypoint"].split(":")[0].split(".")[0]
    if top_package == "app" or top_package in sys.stdlib_module_names:
        fail("shadowed_host_module")
    check_entrypoint(root, manifest["entrypoint"])
    if "frontend" in manifest:
        check_frontend(root, manifest["frontend"], deadline=deadline)
    files = migration_inventory(root, manifest.get("migrations"), deadline=deadline)
    if release is not None and migration_paths(files) != migration_paths(release["migrations"]):
        fail("migration_inventory_mismatch")
    check_deadline(deadline)


def migration_paths(files: Sequence[Mapping]) -> dict[str, str]:
    paths = {}
    for item in files:
        if (
            item.keys() != {"path", "sha256"}
            or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None
        ):
            fail("invalid_migration_evidence")
        path = relative_path(item["path"])
        if path.suffix != ".py" or item["path"] in paths:
            fail("invalid_or_duplicate_migration_path")
        paths[item["path"]] = item["sha256"]
    if len({path.casefold() for path in paths}) != len(paths):
        fail("invalid_or_duplicate_migration_path")
    return paths


def release_archive_url(release: Release) -> str:
    owner, repo = repository_coordinates(release["publisher"]["repository"])
    commit = release["commit"]
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        fail("invalid_archive_commit")
    return f"https://codeload.github.com/{owner}/{repo}/tar.gz/{commit}"


def validate_release(release: dict) -> None:
    validate_compatibility(release["compatibility"])
    release_archive_url(cast(Release, release))
    if release["tag"] != "v" + release["version"]:
        fail("release_coordinate_mismatch")
    migration_paths(release["migrations"])


def validate_entry(value: object, *, generated_at: datetime | None = None) -> RegistryEntry:
    bounded_value(value)
    return checked_entry(value, generated_at)


def read_entry(raw: bytes) -> RegistryEntry:
    return checked_entry(decode_document(raw, limit=INDEX_BYTES), None)


def checked_entry(value: object, generated_at: datetime | None) -> RegistryEntry:
    check_shape(value, "index", entry=True)
    entry = cast(dict, value)
    entry_semantics(entry, generated_at)
    return cast(RegistryEntry, entry)


def entry_semantics(entry: dict, generated_at: datetime | None) -> None:
    unique_names([entry["id"]])
    repository_coordinates(entry["repository"])
    if entry["repository"] != entry["publisher"]["repository"]:
        fail("publisher_repository_mismatch")
    versions = []
    for release in entry["releases"]:
        validate_release(release)
        versions.append(PluginVersion.parse(release["version"]))
    if len(set(versions)) != len(versions) or versions != sorted(versions, reverse=True):
        fail("release_precedence_collision_or_order")
    validate_notices(entry, generated_at)


def validate_notices(entry: dict, generated_at: datetime | None) -> None:
    releases = {release["version"]: release for release in entry["releases"]}
    notices = {notice["version"]: notice for notice in entry["security_status"]}
    if len(notices) != len(entry["security_status"]):
        fail("duplicate_notice")
    for version, notice in notices.items():
        changed = utc_timestamp(notice["changed_at"])
        if generated_at is not None and changed > generated_at:
            fail("future_notice")
        if version not in releases or notice["sha256"] != releases[version]["sha256"]:
            fail("orphan_notice")
        replacement = notice.get("replacement_version")
        if replacement is not None and (
            replacement == version or replacement not in releases or replacement in notices
        ):
            fail("inactive_replacement")


def validate_history(current: dict, previous: dict) -> None:
    old_entries = {entry["id"]: entry for entry in previous["plugins"]}
    new_entries = {entry["id"]: entry for entry in current["plugins"]}
    if old_entries.keys() - new_entries.keys():
        fail("lost_entry_history")
    for plugin_id, old in old_entries.items():
        new = new_entries[plugin_id]
        releases = {item["version"]: item for item in new["releases"]}
        for item in old["releases"]:
            if releases.get(item["version"]) != item:
                fail("changed_release_history")
        notices = {item["version"]: item for item in new["security_status"]}
        for notice in old["security_status"]:
            replacement = notices.get(notice["version"])
            if (
                replacement is None
                or (notice["state"] == "revoked" and replacement["state"] != "revoked")
                or utc_timestamp(replacement["changed_at"]) < utc_timestamp(notice["changed_at"])
            ):
                fail("lost_security_history")


def validate_index(
    value: object,
    *,
    previous: dict | None = None,
    namespace_owners: Mapping[str, int] | None = None,
) -> RegistryIndex:
    bounded_value(value)
    return checked_index(value, previous, namespace_owners)


def checked_index(
    value: object, previous: dict | None, namespace_owners: Mapping[str, int] | None
) -> RegistryIndex:
    check_shape(value, "index")
    index = cast(dict, value)
    generated = utc_timestamp(index["generated_at"])
    unique_names([entry["id"] for entry in index["plugins"]])
    ids = [entry["id"] for entry in index["plugins"]]
    if ids != sorted(ids):
        fail("index_id_order")
    owners = dict(namespace_owners or {})
    for entry in index["plugins"]:
        entry_semantics(entry, generated)
        namespace = entry["id"].split(".")[0]
        owner = entry["publisher"]["owner_id"]
        if owners.setdefault(namespace, owner) != owner:
            fail("namespace_owner_mismatch")
    if previous is not None:
        validate_history(index, previous)
    return cast(RegistryIndex, index)


def read_index(
    raw: bytes,
    *,
    previous: dict | None = None,
    namespace_owners: Mapping[str, int] | None = None,
) -> RegistryIndex:
    return checked_index(decode_document(raw, limit=INDEX_BYTES), previous, namespace_owners)
