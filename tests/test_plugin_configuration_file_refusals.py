"""Private secret files, release profiles and journal records refuse unsafe states."""

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest

from app.core.plugin_types import PluginStateError
from app.services.operations import plugin_configuration_files as files
from app.services.operations.plugin_configuration_files import (
    PROFILE_KEY,
    CandidateConfiguration,
    ConfigurationScope,
    Mutation,
    PluginSettingsError,
    PrivateSecrets,
    adopted_file,
    cache_inventory,
    candidate_document,
    candidate_inputs,
    check_remaining_secrets,
    configuration_folders,
    create_profile,
    file_inventory,
    legacy_candidate_document,
    mutation_directory,
    profile_root,
    release_key,
    retained_secret_stamp,
    save_mutation,
    secret_filename,
    secret_value,
)
from app.services.operations.plugin_state_storage import atomic_file, private_directory

PLUGIN = "example.files"
TOKEN = "synthetic-file-secret-value-for-tests-only"
DESCRIPTORS = [{"name": "api_token", "title": {"tr": "Anahtar", "en": "Key"}, "min_length": 8}]
CANDIDATE = "." + "candidate-" + "c" * 64


def private(path: Path) -> Path:
    with private_directory(path, create=True):
        return path


def adopted(tmp_path: Path, name="adopted-token", value=TOKEN, mode=0o600) -> Path:
    path = tmp_path.resolve() / name
    path.write_text(value)
    path.chmod(mode)
    return path


def secrets(root: Path) -> PrivateSecrets:
    return PrivateSecrets(root, PLUGIN, DESCRIPTORS)


def test_secret_names_outside_the_manifest_grammar_are_refused():
    with pytest.raises(PluginSettingsError, match="^invalid_secret_name$"):
        secret_filename(PLUGIN, "Upper-Case")
    with pytest.raises(PluginStateError, match="invalid_plugin_id"):
        secret_filename("../escape", "api_token")
    assert secret_filename(PLUGIN, "api_token") == f"{PLUGIN}.api_token"


@pytest.mark.parametrize(
    ("raw", "minimum"),
    [(b"\xff\xfe", 1), (b"value\x00tail", 1), (b"", 0), (b"short", 8), (b"x" * 16385, 1)],
    ids=["not-utf8", "nul", "empty", "too-short", "too-large"],
)
def test_secret_values_must_be_bounded_text(raw, minimum):
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        secret_value(raw, minimum)


def test_secret_value_accepts_text_at_minimum_length():
    assert secret_value(b"12345678", 8) == "12345678"


@pytest.mark.parametrize("path", [Path("relative/token"), Path("/"), Path("/tmp/../token")])
def test_adopted_secret_path_must_be_absolute_and_plain(path):
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        adopted_file(path, 1)


def test_adopted_secret_readable_by_group_is_refused(tmp_path):
    path = adopted(tmp_path, mode=0o640)
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        adopted_file(path, 8)
    path.chmod(0o600)
    assert adopted_file(path, 8) == TOKEN


def test_undeclared_secret_names_are_refused(tmp_path):
    with pytest.raises(PluginSettingsError, match="^undeclared_secret$"):
        secrets(tmp_path).descriptor("other_token")


def test_rotation_requires_a_provisioned_host_file(tmp_path):
    store = secrets(tmp_path / "secrets")
    with pytest.raises(PluginSettingsError, match="^secret_not_set$"):
        store.write("api_token", TOKEN, rotate=True)
    store.write("api_token", TOKEN, rotate=False)
    store.write("api_token", TOKEN + "-next", rotate=True)
    assert store.read_file("api_token") == TOKEN + "-next"


def test_adopted_secret_cannot_be_rotated_or_rebound_in_the_host(tmp_path):
    store = secrets(tmp_path / "secrets")
    source = adopted(tmp_path)
    store.bind("api_token", source)
    with pytest.raises(PluginSettingsError, match="^rotate_at_source$"):
        store.write("api_token", TOKEN + "-next", rotate=True)
    with pytest.raises(PluginSettingsError, match="^secret_already_set$"):
        store.bind("api_token", source)
    assert store.read_file("api_token") == TOKEN


def test_source_rotation_without_binding_reports_missing_source(tmp_path):
    store = secrets(private(tmp_path / "secrets"))
    with pytest.raises(PluginSettingsError, match="^secret_source_missing$"):
        store.rotate_source("api_token", adopted(tmp_path), TOKEN + "-next")


def test_source_rotation_refuses_unreachable_bound_file(tmp_path):
    root = private(tmp_path / "secrets")
    blocker = tmp_path.resolve() / "not-a-directory"
    blocker.write_text("x")
    selected = blocker / "token"
    with private_directory(root) as directory:
        atomic_file(directory, f"{PLUGIN}.api_token.source", os.fsencode(selected))
    with pytest.raises(PluginSettingsError, match="^rotate_at_source$"):
        secrets(root).rotate_source("api_token", selected, TOKEN + "-next")


def test_source_rotation_refuses_group_writable_source_directory(tmp_path):
    folder = tmp_path.resolve() / "shared"
    folder.mkdir()
    source = adopted(folder)
    store = secrets(tmp_path / "secrets")
    store.bind("api_token", source)
    folder.chmod(0o770)
    try:
        with pytest.raises(PluginSettingsError, match="^rotate_at_source$"):
            store.rotate_source("api_token", source, TOKEN + "-next")
    finally:
        folder.chmod(0o700)
    assert source.read_text() == TOKEN
    store.rotate_source("api_token", source, TOKEN + "-next")
    assert source.read_text() == TOKEN + "-next"


def test_secret_writes_into_shared_root_are_unavailable(tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    root.chmod(0o755)
    store = secrets(root)
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        store.write("api_token", TOKEN, rotate=False)
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        store.bind("api_token", adopted(tmp_path))
    assert sorted(path.name for path in root.iterdir()) == []


def test_retained_secret_listing_and_removal_tolerate_missing_root(tmp_path):
    store = secrets(tmp_path / "absent")
    assert store.retained_names() == ()
    store.remove_retained("api_token")
    assert not (tmp_path / "absent").exists()


def test_removal_refuses_root_that_is_not_private(tmp_path):
    root = tmp_path / "shared"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    with pytest.raises(PluginSettingsError, match="^secret_unavailable$"):
        secrets(root).remove_retained("api_token")


def test_removal_clears_interrupted_temporaries_of_the_same_secret(tmp_path):
    root = tmp_path / "secrets"
    store = secrets(root)
    store.write("api_token", TOKEN, rotate=False)
    leftover = root / f".{PLUGIN}.api_token.{'a' * 32}.tmp"
    unrelated = root / f".{PLUGIN}.other.{'b' * 32}.tmp"
    leftover.write_text(TOKEN)
    unrelated.write_text(TOKEN)
    assert store.retained_names() == ("api_token", "other")
    store.remove("api_token")
    assert not leftover.exists() and unrelated.exists()
    assert store.retained_names() == ("other",)


def test_candidate_inputs_drop_unknown_and_newly_invalid_retained_values():
    manifest = {
        "settings_schema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                "label": {"type": "string", "maxLength": 8},
            },
            "additionalProperties": False,
        }
    }
    retained = {"limit": 50, "label": "kept", "removed": True}
    assert candidate_inputs(manifest, retained, {}) == {"limit": 2, "label": "kept"}
    assert candidate_inputs(manifest, retained, {"limit": 4})["limit"] == 4


def test_cache_inventory_counts_top_entries_and_stamps_nested_content(tmp_path):
    assert cache_inventory(tmp_path / "absent") == (0, None)
    cache = private(tmp_path / "cache")
    (cache / "nested").mkdir(mode=0o700)
    (cache / "nested" / "entry").write_bytes(b"x")
    count, stamp = cache_inventory(cache)
    assert count == 1 and stamp
    (cache / "nested" / "second").write_bytes(b"y")
    assert cache_inventory(cache)[1] != stamp


def test_cache_entry_lost_during_scan_invalidates_inventory(tmp_path, monkeypatch):
    cache = private(tmp_path / "cache")

    def vanished(directory, update):
        raise FileNotFoundError

    monkeypatch.setattr(files, "tree_stamp", vanished)
    with pytest.raises(PluginSettingsError, match="^cache_inventory_changed$"):
        cache_inventory(cache)


def test_file_inventory_lost_entry_is_an_inventory_change(tmp_path):
    root = private(tmp_path / "root")
    (root / "entry").write_bytes(b"x")

    def vanished(name):
        raise FileNotFoundError

    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        file_inventory(root, vanished)
    assert file_inventory(tmp_path / "absent", lambda name: True) == {}


def test_secret_stamp_records_unreadable_adopted_source(tmp_path):
    root = tmp_path / "secrets"
    store = secrets(root)
    source = adopted(tmp_path)
    store.bind("api_token", source)
    bound = retained_secret_stamp(root, PLUGIN)
    source.unlink()
    missing = retained_secret_stamp(root, PLUGIN)
    assert bound != missing
    assert retained_secret_stamp(root, PLUGIN) == missing


def test_configuration_folders_include_profiles_and_owned_drafts(tmp_path):
    root = private(tmp_path / "secrets")
    profile = private(root / f".profile-{PLUGIN}-{'d' * 32}")
    foreign = private(root / f".profile-example.other-{'e' * 32}")
    owned = private(root / CANDIDATE)
    (owned / f".{PLUGIN}.lock").touch()
    unowned = private(root / ("." + "candidate-" + "f" * 64))
    assert configuration_folders(root, PLUGIN) == sorted([root, profile, owned])
    assert foreign not in configuration_folders(root, PLUGIN)
    assert unowned not in configuration_folders(root, PLUGIN)
    assert configuration_folders(tmp_path / "absent", PLUGIN) == [tmp_path / "absent"]


def test_removal_without_recorded_members_is_an_inventory_change(tmp_path):
    scope = ConfigurationScope(PLUGIN, {}, private(tmp_path / "secrets"))
    mutation = Mutation("m", "secret_remove", ("api_token",), "operator", None)
    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        check_remaining_secrets(scope, mutation, ("api_token",))


async def test_journal_lock_with_wrong_mode_is_unavailable(tmp_path):
    root = private(tmp_path / "secrets")
    lock = root / f".{PLUGIN}.lock"
    lock.touch()
    lock.chmod(0o644)
    with pytest.raises(PluginSettingsError, match="^configuration_journal_unavailable$"):
        async with mutation_directory(root, PLUGIN):
            pytest.fail("unsafe journal lock was accepted")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b'{"generation": 2, "values": {"limit": 3}}', {"generation": 2, "values": {"limit": 3}}),
        (b'{"generation": true, "values": {}}', None),
        (b'{"generation": 1, "values": [], "extra": 1}', None),
        (b"[1, 2]", None),
        (b"\xff", None),
    ],
    ids=["valid", "boolean-generation", "extra-key", "list", "not-utf8"],
)
def test_legacy_candidate_document_requires_exact_shape(tmp_path, content, expected):
    root = private(tmp_path / "draft")
    with private_directory(root) as directory:
        atomic_file(directory, PLUGIN + ".settings", content)
        assert legacy_candidate_document(directory, PLUGIN) == expected
        atomic_file(directory, ".expiry", b"[]")
        assert legacy_candidate_document(directory, PLUGIN) is None


def test_candidate_document_falls_back_to_legacy_draft_only_without_settings_secret(tmp_path):
    root = private(tmp_path / "draft")
    with private_directory(root) as directory:
        atomic_file(directory, PLUGIN + ".settings", b'{"generation": 4, "values": {"a": 1}}')
    scope = ConfigurationScope(PLUGIN, {}, root)
    assert candidate_document(scope) == {"generation": 4, "values": {"a": 1}}
    shadowed = ConfigurationScope(
        PLUGIN, {"secrets": [{"name": "settings", "min_length": 8}]}, root
    )
    assert candidate_document(shadowed) == {"values": {}, "generation": 0}
    assert candidate_document(ConfigurationScope(PLUGIN, {}, tmp_path / "absent")) == {
        "values": {},
        "generation": 0,
    }


def configuration(presence, staged):
    return CandidateConfiguration({}, presence, staged, {}, 1, None, None, 0, "stamp")


def test_profile_creation_copies_existing_and_staged_secrets(tmp_path):
    descriptors = [*DESCRIPTORS, {"name": "second", "min_length": 8}]
    existing = PrivateSecrets(tmp_path / "secrets", PLUGIN, descriptors)
    existing.write("api_token", TOKEN, rotate=False)
    staged = PrivateSecrets(tmp_path / "draft", PLUGIN, descriptors)
    staged.write("second", TOKEN + "-staged", rotate=False)
    folder = tmp_path / "secrets" / f".profile-{PLUGIN}-{'a' * 32}"
    create_profile(
        folder,
        existing,
        staged,
        configuration(("api_token", "second"), {"second": TOKEN + "-staged"}),
    )
    result = PrivateSecrets(folder, PLUGIN, descriptors)
    assert result.read_file("api_token") == TOKEN
    assert result.read_file("second") == TOKEN + "-staged"


def test_profile_creation_rolls_back_when_staged_secret_changed(tmp_path):
    existing = secrets(tmp_path / "secrets")
    staged = secrets(tmp_path / "draft")
    staged.write("api_token", TOKEN, rotate=False)
    folder = tmp_path / "secrets" / f".profile-{PLUGIN}-{'b' * 32}"
    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        create_profile(
            folder, existing, staged, configuration(("api_token",), {"api_token": "other-value"})
        )
    assert not folder.exists()


def test_profile_creation_rebinds_adopted_sources(tmp_path):
    existing = secrets(tmp_path / "secrets")
    source = adopted(tmp_path)
    existing.bind("api_token", source)
    folder = tmp_path / "secrets" / f".profile-{PLUGIN}-{'c' * 32}"
    create_profile(folder, existing, secrets(tmp_path / "draft"), configuration(("api_token",), {}))
    assert (folder / f"{PLUGIN}.api_token.source").exists()
    assert secrets(folder).read_file("api_token") == TOKEN


def test_profile_root_selects_only_existing_well_formed_capsules(tmp_path):
    manifest = {"id": PLUGIN, "version": "1.0.0"}
    key = release_key(manifest)
    root = private(tmp_path / "secrets")
    assert release_key({"id": PLUGIN}) is None
    assert profile_root(root, PLUGIN, {}, manifest) == root
    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        profile_root(root, PLUGIN, {PROFILE_KEY: {key: {"capsule": "../escape"}}}, manifest)
    selected = {PROFILE_KEY: {key: {"capsule": "a" * 32}}}
    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        profile_root(root, PLUGIN, selected, manifest)
    capsule = private(root / f".profile-{PLUGIN}-{'a' * 32}")
    assert profile_root(root, PLUGIN, selected, manifest) == capsule


def test_journal_record_over_limit_is_refused(tmp_path):
    root = private(tmp_path / "secrets")
    scope = ConfigurationScope(PLUGIN, {}, root)
    mutation = Mutation("m", "settings", tuple(f"k{i:05}" for i in range(9000)), "operator", None)
    with private_directory(root) as directory:
        with pytest.raises(PluginSettingsError, match="^configuration_journal_limit$"):
            save_mutation(directory, scope, mutation, replace_file=False)
    assert not (root / f".{PLUGIN}.intent").exists()


def test_detached_cache_delete_tolerates_missing_entry(tmp_path):
    root = private(tmp_path / "cache")
    with private_directory(root) as directory:
        files.delete_cache(directory, "already-gone")
    assert list(root.iterdir()) == []


async def test_cancelled_cache_removal_waits_for_worker_before_propagating(tmp_path, monkeypatch):
    root = private(tmp_path / "cache")
    (root / "detached").mkdir(mode=0o700)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = files.delete_cache

    def slow_delete(directory, name):
        entered.set()
        release.wait(5)
        original(directory, name)
        finished.set()

    monkeypatch.setattr(files, "delete_cache", slow_delete)
    with private_directory(root) as directory:
        task = asyncio.create_task(files.remove_detached_cache(directory, "detached"))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert finished.is_set()
    assert not (root / "detached").exists()


def test_pending_configurations_scan_drafts_and_profiles(tmp_path):
    root = private(tmp_path / "secrets")
    draft = private(root / CANDIDATE)
    profile = private(root / f".profile-{PLUGIN}-{'a' * 32}")
    for folder in (root, draft, profile):
        (folder / f".{PLUGIN}.intent").write_text(json.dumps({}))
    (root / "unrelated.txt").write_text("x")
    assert sorted(files.pending_configurations(root)) == sorted(
        [(root, PLUGIN), (draft, PLUGIN), (profile, PLUGIN)]
    )
    assert files.pending_configurations(tmp_path / "absent") == []
