"""Manifest semantics: settings schemas, receivers, migration evidence and registry history."""

from datetime import UTC, datetime

import pytest

from app.core import plugin_manifest as manifest
from app.core.plugin_validation import PluginValidationError

SHA = "ab" * 32


def refused(call, *args, **kwargs) -> str:
    with pytest.raises(PluginValidationError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


# ---- settings -------------------------------------------------------------------------------


def schema(**fields) -> dict:
    return {"properties": fields}


def test_setting_values_check_type_enum_and_bounds():
    field = {"type": "integer", "minimum": 1, "maximum": 5, "enum": [1, 3, 5]}
    manifest.setting_value(3, field)
    assert refused(manifest.setting_value, "3", field) == "setting_value_type"
    assert refused(manifest.setting_value, 2, field) == "setting_value_enum"
    assert refused(manifest.setting_value, 7, {"type": "integer", "maximum": 5}) == (
        "schema_numeric_bounds"
    )
    assert refused(manifest.setting_value, "ab", {"type": "string", "minLength": 3}) == (
        "schema_string_length"
    )
    manifest.setting_value("abc", {"type": "string", "minLength": 3, "maxLength": 3})


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"a": {"type": "string", "minimum": 1}}, "numeric_keyword_type"),
        ({"a": {"type": "boolean", "maximum": 1}}, "numeric_keyword_type"),
        ({"a": {"type": "integer", "minLength": 1}}, "length_keyword_type"),
        ({"a": {"type": "integer", "minimum": 5, "maximum": 2}}, "setting_bounds_order"),
        ({"a": {"type": "string", "minLength": 5, "maxLength": 2}}, "setting_bounds_order"),
        ({"a": {"type": "integer", "enum": [1, "x"]}}, "setting_value_type"),
        ({"a": {"type": "integer", "minimum": 5, "enum": [1]}}, "schema_numeric_bounds"),
        ({"a": {"type": "integer", "default": "x"}}, "setting_value_type"),
        ({"a": {"type": "integer", "maximum": 3, "default": 4}}, "schema_numeric_bounds"),
    ],
)
def test_settings_schema_rejections(fields, code):
    assert refused(manifest.validate_settings_schema, schema(**fields)) == code


def test_settings_schema_requires_declared_properties():
    broken = {"properties": {}, "required": ["ghost"]}
    assert refused(manifest.validate_settings_schema, broken) == "unknown_required_setting"
    manifest.validate_settings_schema(
        {"properties": {"a": {"type": "string", "default": "x"}}, "required": ["a"]}
    )


def test_validate_settings_applies_defaults_and_keeps_given_values():
    declared = {
        "properties": {
            "interval": {"type": "integer", "minimum": 1, "default": 5},
            "label": {"type": "string"},
            "ratio": {"type": "number", "default": 0.5},
        },
        "required": ["label"],
    }
    assert manifest.validate_settings(declared, {"label": "x"}) == {
        "interval": 5,
        "label": "x",
        "ratio": 0.5,
    }
    assert manifest.validate_settings(declared, {"label": "x", "interval": 9})["interval"] == 9


def test_validate_settings_rejections():
    declared = {"properties": {"n": {"type": "integer", "minimum": 1}}, "required": ["n"]}
    assert refused(manifest.validate_settings, declared, {}) == "missing_required_setting"
    assert refused(manifest.validate_settings, declared, {"n": 1, "x": 2}) == "unknown_setting"
    assert refused(manifest.validate_settings, declared, {"n": 0}) == "schema_numeric_bounds"
    assert refused(manifest.validate_settings, declared, {"n": "1"}) == "setting_value_type"


def test_configuration_requirements_list_missing_settings_and_secrets_sorted():
    declared = {
        "settings_schema": {
            "properties": {
                "b": {"type": "string"},
                "a": {"type": "string"},
                "c": {"type": "string", "default": "x"},
            },
            "required": ["b", "a", "c"],
        },
        "secrets": [
            {"name": "z", "required_for_activation": True},
            {"name": "y", "required_for_activation": True},
            {"name": "w"},
            {"name": "v", "required_for_activation": True},
        ],
    }
    result = manifest.configuration_requirements(declared, {"b": "1"}, ["v"])
    assert result.missing_settings == ("a",)
    assert result.missing_secrets == ("y", "z")
    empty = manifest.configuration_requirements({}, {}, [])
    assert (empty.missing_settings, empty.missing_secrets) == ((), ())


# ---- public receivers -----------------------------------------------------------------------


def receiver(**overrides) -> dict:
    base = {
        "handler": "on_event",
        "secret": "hook_token",
        "path": "/webhooks/sample-hook",
        "max_body_bytes": 1000,
        "requests_per_minute": 10,
    }
    return {**base, **overrides}


def receiver_manifest(*receivers, secrets=True, webhooks=True, min_length=32) -> dict:
    return {
        "id": "acme.sample",
        "extensions": ["webhooks"] if webhooks else [],
        "permissions": {"secrets": secrets},
        "secrets": [{"name": "hook_token", "min_length": min_length}],
        "public_receivers": list(receivers),
    }


def test_public_receivers_accept_a_valid_declaration_and_skip_when_absent():
    manifest.validate_public_receivers({"id": "acme.sample"})
    manifest.validate_public_receivers(receiver_manifest())
    manifest.validate_public_receivers(receiver_manifest(receiver()))
    manifest.validate_public_receivers(
        receiver_manifest(receiver()), receiver_owners={"/webhooks/sample-hook": "acme.sample"}
    )


@pytest.mark.parametrize(
    ("built", "code"),
    [
        (receiver_manifest(receiver(), webhooks=False), "receiver_permissions"),
        (receiver_manifest(receiver(), secrets=False), "receiver_permissions"),
        (receiver_manifest(receiver(), receiver(path="/webhooks/other")), "receiver_collision"),
        (
            receiver_manifest(receiver(), receiver(handler="other", path="/webhooks/other")),
            "receiver_collision",
        ),
        (receiver_manifest(receiver(handler="Bad")), "invalid_receiver_handler"),
        (receiver_manifest(receiver(secret="9x")), "invalid_receiver_secret"),
        (receiver_manifest(receiver(path="/hooks/x")), "invalid_receiver_path"),
        (receiver_manifest(receiver(path="/webhooks/UP")), "invalid_receiver_path"),
        (receiver_manifest(receiver(secret="absent")), "receiver_secret"),
        (receiver_manifest(receiver(), min_length=31), "receiver_secret"),
    ],
)
def test_public_receiver_rejections(built, code):
    assert refused(manifest.validate_public_receivers, built) == code


def test_public_receivers_cannot_take_core_paths_or_other_plugins_paths():
    core = next(iter(manifest.CORE_RECEIVER_PATHS))
    assert (
        refused(manifest.validate_public_receivers, receiver_manifest(receiver(path=core)))
        == "reserved_receiver_path"
    )
    assert (
        refused(
            manifest.validate_public_receivers,
            receiver_manifest(receiver()),
            receiver_owners={"/webhooks/sample-hook": "other.plugin"},
        )
        == "receiver_owner_mismatch"
    )


# ---- migrations and release evidence --------------------------------------------------------


def test_migration_paths_returns_a_digest_map_and_rejects_bad_evidence():
    files = [{"path": "m/001_a.py", "sha256": SHA}, {"path": "m/002_b.py", "sha256": SHA}]
    assert manifest.migration_paths(files) == {"m/001_a.py": SHA, "m/002_b.py": SHA}
    for bad, code in (
        ([{"path": "m/a.py"}], "invalid_migration_evidence"),
        ([{"path": "m/a.py", "sha256": "z" * 64}], "invalid_migration_evidence"),
        ([{"path": "m/a.py", "sha256": SHA, "x": 1}], "invalid_migration_evidence"),
        ([{"path": "m/a.sql", "sha256": SHA}], "invalid_or_duplicate_migration_path"),
        (
            [{"path": "m/a.py", "sha256": SHA}, {"path": "m/a.py", "sha256": SHA}],
            "invalid_or_duplicate_migration_path",
        ),
        (
            [{"path": "m/A.py", "sha256": SHA}, {"path": "m/a.py", "sha256": SHA}],
            "invalid_or_duplicate_migration_path",
        ),
        ([{"path": "../a.py", "sha256": SHA}], "invalid_relative_path"),
    ):
        assert refused(manifest.migration_paths, bad) == code


def test_release_archive_url_pins_the_commit_on_the_publishers_repository():
    release = {
        "commit": "c" * 40,
        "publisher": {"repository": "https://github.com/acme/sample"},
    }
    assert manifest.release_archive_url(release) == (
        "https://codeload.github.com/acme/sample/tar.gz/" + "c" * 40
    )
    for commit in ("c" * 39, "C" * 40, "main"):
        broken = {**release, "commit": commit}
        assert refused(manifest.release_archive_url, broken) == "invalid_archive_commit"
    other = {**release, "publisher": {"repository": "https://example.com/x/y"}}
    assert refused(manifest.release_archive_url, other) == "invalid_repository"


# ---- registry entries -----------------------------------------------------------------------


def release(version="1.0.0", sha=SHA) -> dict:
    return {"version": version, "sha256": sha}


def notice(version="1.0.0", sha=SHA, changed="2026-02-01T00:00:00Z", state="advisory", **extra):
    return {"version": version, "sha256": sha, "changed_at": changed, "state": state, **extra}


def entry(releases, notices) -> dict:
    return {"releases": releases, "security_status": notices}


NOW = datetime(2026, 3, 1, tzinfo=UTC)


def test_notices_must_match_releases_and_not_be_from_the_future():
    manifest.validate_notices(entry([release()], [notice()]), NOW)
    manifest.validate_notices(entry([release()], [notice(changed="2030-01-01T00:00:00Z")]), None)
    cases = [
        (entry([release()], [notice(), notice()]), "duplicate_notice"),
        (entry([release()], [notice(changed="2027-01-01T00:00:00Z")]), "future_notice"),
        (entry([release()], [notice(version="2.0.0")]), "orphan_notice"),
        (entry([release()], [notice(sha="0" * 64)]), "orphan_notice"),
        (entry([release()], [notice(replacement_version="1.0.0")]), "inactive_replacement"),
        (entry([release()], [notice(replacement_version="9.9.9")]), "inactive_replacement"),
        (
            entry(
                [release(), release("2.0.0")],
                [notice(replacement_version="2.0.0"), notice("2.0.0")],
            ),
            "inactive_replacement",
        ),
    ]
    for built, code in cases:
        assert refused(manifest.validate_notices, built, NOW) == code
    manifest.validate_notices(
        entry([release(), release("2.0.0")], [notice(replacement_version="2.0.0")]), NOW
    )


def history_entry(releases, notices) -> dict:
    return {"id": "acme.sample", "releases": releases, "security_status": notices}


def test_history_must_keep_every_entry_release_and_notice_unchanged():
    old = {"plugins": [history_entry([release()], [notice(state="revoked")])]}
    same = {"plugins": [history_entry([release()], [notice(state="revoked")])]}
    manifest.validate_history(same, old)
    grown = {"plugins": [history_entry([release(), release("2.0.0")], [notice(state="revoked")])]}
    manifest.validate_history(grown, old)
    cases = [
        ({"plugins": []}, "lost_entry_history"),
        ({"plugins": [history_entry([release("2.0.0")], [])]}, "changed_release_history"),
        ({"plugins": [history_entry([release(sha="0" * 64)], [])]}, "changed_release_history"),
        ({"plugins": [history_entry([release()], [])]}, "lost_security_history"),
        (
            {"plugins": [history_entry([release()], [notice(state="advisory")])]},
            "lost_security_history",
        ),
        (
            {
                "plugins": [
                    history_entry(
                        [release()], [notice(changed="2026-01-01T00:00:00Z", state="revoked")]
                    )
                ]
            },
            "lost_security_history",
        ),
    ]
    for current, code in cases:
        assert refused(manifest.validate_history, current, old) == code
    manifest.validate_history(
        {
            "plugins": [
                history_entry(
                    [release()], [notice(state="revoked", changed="2026-03-01T00:00:00Z")]
                )
            ]
        },
        {"plugins": [history_entry([release()], [notice(state="advisory")])]},
    )
