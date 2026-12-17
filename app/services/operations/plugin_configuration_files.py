"""Private files, release profiles and durable configuration journal records."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from uuid import NAMESPACE_OID, uuid5

from app.core.plugin_manifest import setting_value, validate_settings
from app.core.plugin_paths import pinned_directory
from app.core.plugin_types import (
    Candidate,
    CatalogDocument,
    PluginStateError,
    SecretDescriptor,
)
from app.core.plugin_validation import PluginValidationError
from app.services.operations.plugin_activation_records import (
    ActorCategory,
)
from app.services.operations.plugin_state_storage import (
    SHA256,
    atomic_file,
    canonical_json,
    check_id,
    digest,
    private_directory,
    read_private_file,
)

EMPTY_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


SECRET_BYTES = 16 * 1024


BINDING_BYTES = 4096


MANIFEST_FIELD = re.compile(r"[a-z][a-z0-9_]{0,47}")


JOURNAL_BYTES = 64 * 1024


class PluginSettingsError(ValueError):
    """Stable management or secret availability code."""


def secret_filename(plugin_id: str, name: str) -> str:
    check_id(plugin_id)
    if not MANIFEST_FIELD.fullmatch(name):
        raise PluginSettingsError("invalid_secret_name")
    return f"{plugin_id}.{name}"


def retained_secret_name(plugin_id: str, filename: str) -> str | None:
    prefix = re.escape(plugin_id) + r"\.([a-z][a-z0-9_]{0,47})(?:\.source)?"
    match = re.fullmatch(prefix + r"|\." + prefix + r"\.[0-9a-f]{32}\.tmp", filename)
    return (match[1] or match[2]) if match else None


def secret_value(raw: bytes, minimum: int) -> str:
    try:
        value = raw.decode("utf-8")
    except UnicodeError:
        raise PluginSettingsError("secret_unavailable") from None
    if len(raw) > SECRET_BYTES or len(value) < minimum or not value or "\0" in value:
        raise PluginSettingsError("secret_unavailable")
    return value


@contextmanager
def adopted_stream(path: Path) -> Iterator[BinaryIO]:
    """Open through no-follow directory descriptors; atomic rotation is visible."""
    if not path.is_absolute() or len(path.parts) < 2 or ".." in path.parts:
        raise PluginSettingsError("secret_unavailable")
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, os.geteuid()}
                or not info.st_mode & stat.S_IRUSR
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > SECRET_BYTES
            ):
                raise PluginSettingsError("secret_unavailable")
            yield stream
    finally:
        os.close(fd)


def adopted_file(path: Path, minimum: int) -> str:
    with adopted_stream(path) as stream:
        return secret_value(stream.read(SECRET_BYTES + 1).rstrip(b"\r\n"), minimum)


class PrivateSecrets:
    def __init__(self, root: Path, plugin_id: str, descriptors: Sequence[SecretDescriptor]):
        self.root, self.plugin_id = root, plugin_id
        self.descriptors = {item["name"]: item for item in descriptors}

    def descriptor(self, name: str) -> tuple[str, int]:
        descriptor = self.descriptors.get(name)
        if descriptor is None:
            raise PluginSettingsError("undeclared_secret")
        return secret_filename(self.plugin_id, name), descriptor["min_length"]

    def read_file(self, name: str) -> str:
        filename, minimum = self.descriptor(name)
        try:
            with private_directory(self.root) as directory:
                try:
                    raw = read_private_file(directory, filename, SECRET_BYTES)
                except FileNotFoundError:
                    bound = read_private_file(directory, filename + ".source", BINDING_BYTES)
                    return adopted_file(Path(os.fsdecode(bound)), minimum)
                return secret_value(raw, minimum)
        except (OSError, PluginStateError):
            raise PluginSettingsError("secret_unavailable") from None

    async def read(self, name: str) -> str | None:
        """P01 Secrets implementation used only by authorized per-call adapters."""
        self.descriptor(name)
        try:
            return await asyncio.to_thread(self.read_file, name)
        except PluginSettingsError:
            return None

    def presence(self) -> dict[str, bool]:
        presence = {}
        for name in self.descriptors:
            try:
                self.read_file(name)
            except PluginSettingsError:
                presence[name] = False
            else:
                presence[name] = True
        return presence

    def write(self, name: str, value: str, *, rotate: bool) -> None:
        filename, minimum = self.descriptor(name)
        try:
            raw = value.encode()
            secret_value(raw, minimum)
            with private_directory(self.root, create=True) as directory:
                adopted = file_exists(directory, filename + ".source")
                provisioned = file_exists(directory, filename)
                if (provisioned or adopted) and not rotate:
                    raise PluginSettingsError("secret_already_set")
                if rotate and adopted:
                    raise PluginSettingsError("rotate_at_source")
                if rotate and not provisioned:
                    raise PluginSettingsError("secret_not_set")
                atomic_file(directory, filename, raw, replace=rotate)
        except (OSError, UnicodeError, PluginStateError):
            raise PluginSettingsError("secret_unavailable") from None

    def bind(self, name: str, path: Path) -> None:
        filename, minimum = self.descriptor(name)
        try:
            adopted_file(path, minimum)
            raw = os.fsencode(path)
            if len(raw) > BINDING_BYTES:
                raise PluginSettingsError("secret_unavailable")
            with private_directory(self.root, create=True) as directory:
                if file_exists(directory, filename) or file_exists(directory, filename + ".source"):
                    raise PluginSettingsError("secret_already_set")
                atomic_file(directory, filename + ".source", raw, replace=False)
        except (OSError, ValueError) as error:
            if isinstance(error, PluginSettingsError):
                raise
            raise PluginSettingsError("secret_unavailable") from None

    def rotate_source(self, name: str, selected: Path, value: str) -> None:
        filename, minimum = self.descriptor(name)
        content = value.encode()
        secret_value(content, minimum)
        try:
            with private_directory(self.root) as directory:
                bound = os.fsdecode(
                    read_private_file(directory, filename + ".source", BINDING_BYTES)
                )
                if selected != Path(bound) or file_exists(directory, filename):
                    raise PluginSettingsError("secret_source_mismatch")
            with adopted_stream(selected) as current, pinned_directory(selected.parent) as parent:
                info, location = os.fstat(current.fileno()), os.fstat(parent)
                if (
                    info.st_uid != os.geteuid()
                    or not info.st_mode & stat.S_IWUSR
                    or location.st_uid != os.geteuid()
                    or location.st_mode & 0o022
                    or not os.path.samestat(
                        info, os.stat(selected.name, dir_fd=parent, follow_symlinks=False)
                    )
                ):
                    raise PluginSettingsError("rotate_at_source")
                atomic_file(parent, selected.name, content)
        except FileNotFoundError:
            raise PluginSettingsError("secret_source_missing") from None
        except OSError:
            raise PluginSettingsError("rotate_at_source") from None

    def remove(self, name: str) -> None:
        self.descriptor(name)
        self.remove_retained(name)

    def remove_retained(self, name: str) -> None:
        filename = secret_filename(self.plugin_id, name)
        try:
            with private_directory(self.root) as directory:
                # Remove the reference first so a previous adoption cannot reappear.
                unlink_file(directory, filename + ".source")
                unlink_file(directory, filename)
                for entry in os.listdir(directory):
                    if retained_secret_name(self.plugin_id, entry) == name:
                        unlink_file(directory, entry)
                os.fsync(directory)
        except FileNotFoundError:
            return
        except (OSError, PluginStateError):
            raise PluginSettingsError("secret_unavailable") from None

    def retained_names(self) -> tuple[str, ...]:
        try:
            with private_directory(self.root) as directory:
                files = os.listdir(directory)
        except FileNotFoundError:
            return ()
        return tuple(
            sorted(
                {
                    name
                    for file in files
                    if (name := retained_secret_name(self.plugin_id, file)) is not None
                }
            )
        )


def file_exists(directory: int, filename: str) -> bool:
    try:
        os.stat(filename, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def unlink_file(directory: int, filename: str) -> None:
    try:
        os.unlink(filename, dir_fd=directory)
    except FileNotFoundError:
        pass


@dataclass(frozen=True)
class PurgePreview:
    plugin_id: str
    plugin_generation: int
    settings_generation: int | None
    setting_keys: tuple[str, ...]
    secret_keys: tuple[str, ...]
    cache_entries: int
    secret_stamp: str
    cache_stamp: str | None


@dataclass(frozen=True)
class SecretWrite:
    value: str
    rotate: bool = False


@dataclass(frozen=True)
class CandidateSetup:
    """A resolved host candidate, with its exact verified TOML."""

    candidate: Candidate
    manifest_bytes: bytes


@dataclass(frozen=True)
class ConfigurationScope:
    plugin_id: str
    manifest: Mapping
    root: Path
    candidate: dict | None = None
    snapshot: CatalogDocument | None = None
    expires_at: datetime | None = None

    def settings_file(self) -> str:
        return "." + self.plugin_id + ".settings.json"


@dataclass(frozen=True)
class CandidateConfiguration:
    values: dict
    presence: tuple[str, ...]
    staged_secrets: dict[str, str] = field(repr=False)
    staged_values: dict
    generation: int
    predecessor: str | None
    source_version: str | None
    plugin_generation: int
    stamp: str


PROFILE_KEY = "$release_profiles"


def release_key(manifest: Mapping) -> str | None:
    if not isinstance(manifest.get("id"), str) or not isinstance(manifest.get("version"), str):
        return None
    return digest(canonical_json([manifest["id"], manifest["version"]]))


def stored_settings(document: dict, manifest: Mapping) -> dict:
    profile = document.get(PROFILE_KEY, {}).get(release_key(manifest))
    return profile["values"] if profile else {k: v for k, v in document.items() if k != PROFILE_KEY}


def candidate_inputs(manifest: Mapping, retained: Mapping, explicit: Mapping) -> dict:
    fields = manifest.get("settings_schema", EMPTY_SCHEMA)["properties"]
    values = {}
    for name, value in retained.items():
        if name not in fields:
            continue
        try:
            setting_value(value, fields[name])
        except PluginValidationError:
            continue  # The new release needs another value or its declared default.
        values[name] = value
    return setting_values(manifest, {**values, **explicit}, partial=True)


@dataclass(frozen=True)
class Mutation:
    id: str
    action: str
    keys: tuple[str, ...]
    actor: ActorCategory
    before: str | None
    purge: PurgePreview | None = None
    members: dict[str, list[int]] | None = None
    started: bool = False

    def result_id(self) -> str:
        return str(uuid5(NAMESPACE_OID, self.id))


def stat_stamp(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def tree_stamp(directory: int, update_digest: Callable[[bytes], None]) -> int:
    names = sorted(os.listdir(directory))
    for name in names:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        update_digest(canonical_json([name, stat_stamp(info)]))
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                tree_stamp(child, update_digest)
            finally:
                os.close(child)
    return len(names)


def cache_inventory(path: Path) -> tuple[int, str | None]:
    try:
        with private_directory(path) as directory:
            hasher = hashlib.sha256(canonical_json(stat_stamp(os.fstat(directory))))
            return tree_stamp(directory, hasher.update), hasher.hexdigest()
    except FileNotFoundError:
        # Only an absent root is an empty cache. An entry lost during scanning invalidates it.
        if os.path.lexists(path):
            raise PluginSettingsError("cache_inventory_changed") from None
        return 0, None


def file_inventory(root: Path, include: Callable[[str], bool]) -> dict[str, list[int]]:
    try:
        with private_directory(root) as directory:
            return {
                name: list(stat_stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)))
                for name in sorted(os.listdir(directory))
                if include(name)
            }
    except FileNotFoundError:
        if os.path.lexists(root):
            raise PluginSettingsError("configuration_inventory_changed") from None
        return {}


def retained_secret_files(root: Path, plugin_id: str, names: Sequence[str] | None = None) -> dict:
    return file_inventory(
        root,
        lambda file: (
            (name := retained_secret_name(plugin_id, file)) is not None
            and (names is None or name in names)
        ),
    )


def retained_secret_stamp(root: Path, plugin_id: str) -> str:
    files = retained_secret_files(root, plugin_id)
    if not files:
        return digest(canonical_json(files))
    adopted = {}
    with private_directory(root) as directory:
        for binding in files:
            if not binding.endswith(".source"):
                continue
            try:
                target = read_private_file(directory, binding, BINDING_BYTES)
                with adopted_stream(Path(os.fsdecode(target))) as stream:
                    adopted[binding] = stat_stamp(os.fstat(stream.fileno()))
            except (OSError, ValueError):
                adopted[binding] = None
    return digest(canonical_json([files, adopted]))


def configuration_folders(root: Path, plugin_id: str) -> list[Path]:
    folders = [root]
    try:
        with private_directory(root) as directory:
            for name in os.listdir(directory):
                if re.fullmatch(r"\.profile-" + re.escape(plugin_id) + r"-[0-9a-f]{32}", name):
                    folders.append(root / name)
                if name.startswith(".candidate-") and SHA256.fullmatch(name[11:]):
                    with private_directory(root / name) as draft:
                        if file_exists(draft, f".{plugin_id}.lock"):
                            folders.append(root / name)
    except FileNotFoundError:
        if os.path.lexists(root):
            raise PluginSettingsError("configuration_inventory_changed") from None
    return sorted(folders)


def purge_members(root: Path, plugin_id: str) -> dict:
    members = {}
    for folder in configuration_folders(root, plugin_id):
        prefix = "" if folder == root else folder.name + "/"
        files = retained_secret_files(folder, plugin_id)
        if folder.name.startswith(".candidate-"):
            files.update(
                file_inventory(folder, lambda name: name == "." + plugin_id + ".settings.json")
            )
        members.update((prefix + name, stamp) for name, stamp in files.items())
    members.update(
        ("read-sources/" + name, stamp)
        for name, stamp in read_source_files(root, plugin_id).items()
    )
    return members


def read_source_files(root: Path, plugin_id: str) -> dict[str, list[int]]:
    owner = re.escape(plugin_id)
    pattern = re.compile(
        rf"{owner}\.[0-9a-f]{{64}}\.bearer|\.{owner}\.endpoint-intent"
        rf"|\.{owner}\.[0-9a-f]{{64}}\.bearer\.[0-9a-f]{{32}}\.tmp"
    )
    return file_inventory(root / "read-sources", lambda name: pattern.fullmatch(name) is not None)


def check_remaining_secrets(
    scope: ConfigurationScope, mutation: Mutation, names: Sequence[str] | None = None
) -> None:
    current = (
        purge_members(scope.root, scope.plugin_id)
        if mutation.purge is not None
        else retained_secret_files(scope.root, scope.plugin_id, names)
    )
    if mutation.members is None or any(
        mutation.members.get(name) != stamp for name, stamp in current.items()
    ):
        raise PluginSettingsError("configuration_inventory_changed")


@asynccontextmanager
async def mutation_directory(root: Path, plugin_id: str) -> AsyncIterator[int]:
    with private_directory(root, create=True) as directory:
        lock = os.open(
            f".{plugin_id}.lock",
            os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(lock)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise PluginSettingsError("configuration_journal_unavailable")
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            yield directory
        finally:
            os.close(lock)


def journal_name(scope: ConfigurationScope) -> str:
    return f".{scope.plugin_id}.intent"


def read_mutation(directory: int, scope: ConfigurationScope) -> Mutation | None:
    try:
        raw = json.loads(read_private_file(directory, journal_name(scope), JOURNAL_BYTES))
    except FileNotFoundError:
        return None
    purge = raw.pop("purge")
    if purge is not None:
        purge["setting_keys"] = tuple(purge["setting_keys"])
        purge["secret_keys"] = tuple(purge["secret_keys"])
        purge = PurgePreview(**purge)
    raw["keys"] = tuple(raw["keys"])
    return Mutation(**raw, purge=purge)


def setting_values(manifest: Mapping, values: Mapping[str, object], *, partial: bool) -> dict:
    schema = manifest.get("settings_schema", EMPTY_SCHEMA)
    if partial:
        schema = {**schema, "required": []}
    return validate_settings(schema, values)


def draft_name(setup: CandidateSetup) -> str:
    key = digest(canonical_json([setup.candidate.handle, asdict(setup.candidate.identity)]))
    return f".candidate-{key}"


def legacy_candidate_document(directory: int, plugin_id: str) -> dict | None:
    if file_exists(directory, ".expiry"):
        return None  # Current drafts reserve a separate file, including for a "settings" secret.
    try:
        raw = read_private_file(directory, plugin_id + ".settings", JOURNAL_BYTES)
        value = json.loads(raw)
    except (FileNotFoundError, UnicodeError, ValueError):
        return None
    if (
        isinstance(value, dict)
        and value.keys() == {"generation", "values"}
        and type(value["generation"]) is int
        and isinstance(value["values"], dict)
    ):
        return value
    return None


def candidate_document(scope: ConfigurationScope) -> dict:
    try:
        with private_directory(scope.root) as directory:
            try:
                return json.loads(
                    read_private_file(directory, scope.settings_file(), JOURNAL_BYTES)
                )
            except FileNotFoundError:
                if not any(s["name"] == "settings" for s in scope.manifest.get("secrets", ())):
                    legacy = legacy_candidate_document(directory, scope.plugin_id)
                    if legacy is not None:
                        return legacy
    except FileNotFoundError:
        pass
    return {"values": {}, "generation": 0}


def create_profile(
    folder: Path, existing: PrivateSecrets, staged: PrivateSecrets, config: CandidateConfiguration
) -> None:
    with private_directory(folder.parent, create=True) as parent:
        os.mkdir(folder.name, 0o700, dir_fd=parent)
        try:
            result = PrivateSecrets(
                folder, existing.plugin_id, tuple(existing.descriptors.values())
            )
            for name in config.presence:
                source = staged if name in config.staged_secrets else existing
                filename, minimum = source.descriptor(name)
                with private_directory(source.root) as directory:
                    if file_exists(directory, filename + ".source"):
                        path = Path(
                            os.fsdecode(
                                read_private_file(directory, filename + ".source", BINDING_BYTES)
                            )
                        )
                        result.bind(name, path)
                    else:
                        raw = read_private_file(directory, filename, SECRET_BYTES)
                        value = secret_value(raw, minimum)
                        if name in config.staged_secrets and value != config.staged_secrets[name]:
                            raise PluginSettingsError("configuration_inventory_changed")
                        result.write(name, value, rotate=False)
            os.fsync(parent)
        except BaseException:
            shutil.rmtree(folder.name, dir_fd=parent)
            os.fsync(parent)
            raise


def profile_root(root: Path, plugin_id: str, values: dict, manifest: Mapping) -> Path:
    profile = values.get(PROFILE_KEY, {}).get(release_key(manifest))
    if profile is None:
        return root
    capsule = profile["capsule"]
    if not re.fullmatch(r"[0-9a-f]{32}", capsule):
        raise PluginSettingsError("configuration_inventory_changed")
    path = root / f".profile-{plugin_id}-{capsule}"
    try:
        with private_directory(path):
            return path
    except (OSError, PluginStateError):
        raise PluginSettingsError("configuration_inventory_changed") from None


def scoped_secrets(scope: ConfigurationScope) -> PrivateSecrets:
    return PrivateSecrets(scope.root, scope.plugin_id, ordinary_secrets(scope.manifest))


def ordinary_secrets(manifest: Mapping) -> Sequence[SecretDescriptor]:
    name = manifest.get("read_source", {}).get("secret")
    return tuple(item for item in manifest.get("secrets", ()) if item["name"] != name)


def mutation_stamp(scope: ConfigurationScope, action: str, keys: tuple[str, ...]) -> str:
    if action == "settings":
        files = file_inventory(scope.root, lambda name: name == scope.settings_file())
    else:
        filename = secret_filename(scope.plugin_id, keys[0])
        files = file_inventory(scope.root, lambda name: name in {filename, filename + ".source"})
    return digest(canonical_json(files))


def save_mutation(
    directory: int, scope: ConfigurationScope, mutation: Mutation, *, replace_file: bool
) -> None:
    raw = canonical_json(asdict(mutation))
    if len(raw) > JOURNAL_BYTES:
        raise PluginSettingsError("configuration_journal_limit")
    atomic_file(directory, journal_name(scope), raw, replace=replace_file)


def pending_configurations(root: Path) -> list[tuple[Path, str]]:
    try:
        with private_directory(root) as directory:
            entries = os.listdir(directory)
    except FileNotFoundError:
        return []
    pending = [(root, name) for entry in entries if (name := pending_plugin_id(entry))]
    for entry in entries:
        if not (
            (entry.startswith(".candidate-") and SHA256.fullmatch(entry[11:]))
            or re.fullmatch(r"\.profile-([a-z0-9.-]+)-[0-9a-f]{32}", entry)
        ):
            continue
        candidate = root / entry
        with private_directory(candidate) as directory:
            pending.extend(
                (candidate, name)
                for file in os.listdir(directory)
                if (name := pending_plugin_id(file))
            )
    return pending


def pending_plugin_id(filename: str) -> str | None:
    if not filename.startswith(".") or not filename.endswith(".intent"):
        return None
    plugin_id = filename[1:-7]
    check_id(plugin_id)
    return plugin_id


def delete_cache(directory: int, name: str) -> None:
    try:
        shutil.rmtree(name, dir_fd=directory)
    except FileNotFoundError:
        pass
    os.fsync(directory)


async def remove_detached_cache(directory: int, name: str) -> None:
    worker = asyncio.create_task(asyncio.to_thread(delete_cache, directory, name))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


def clear_mutation(directory: int, scope: ConfigurationScope) -> None:
    unlink_file(directory, journal_name(scope))
    os.fsync(directory)


def changed_settings(before: dict, after: dict) -> tuple[str, ...]:
    return tuple(
        sorted(
            key
            for key in before.keys() | after.keys()
            if key not in before
            or key not in after
            or canonical_json(before[key]) != canonical_json(after[key])
        )
    )
