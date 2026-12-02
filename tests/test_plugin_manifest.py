"""Raw-input corpus and artifact/file cross-checks without candidate execution."""

import ast
import copy
import hashlib
import inspect
import json
import os
import subprocess
import sys
import tomllib
import traceback
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import cast, get_args, get_type_hints
from unittest.mock import AsyncMock

import pytest

from app.core.plugin_manifest import (
    configuration_requirements,
    read_index,
    read_manifest,
    release_archive_url,
    runtime_packages,
    schema_document,
    validate_entry,
    validate_index,
    validate_manifest,
    validate_public_receivers,
    validate_settings,
)
from app.core.plugin_paths import (
    migration_inventory,
    sql_name,
    sql_prefix,
    tool_name,
    unique_names,
)
from app.core.plugin_validation import (
    INDEX_BYTES,
    MAX_COLLECTION,
    PluginValidationError,
    decode_document,
    validate_schema,
)
from scripts.package_plugin_checker import build_checker, case_bytes, check, run_corpus

ROOT = Path(__file__).resolve().parents[1]
CORPUS = json.loads((ROOT / "tests/fixtures/plugin_validation.json").read_text())


@pytest.fixture
def manifest():
    return json.loads((ROOT / "docs/plugins/examples/manifest.json").read_text())


@pytest.fixture
def index():
    return json.loads((ROOT / "docs/plugins/examples/registry-index.json").read_text())


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda case: case["name"])
def test_shared_raw_conformance(case):
    raw = case_bytes(CORPUS, case)
    if case["valid"]:
        check(raw, case["kind"], case["format"])
    else:
        with pytest.raises(ValueError):
            check(raw, case["kind"], case["format"])


def test_corpus_runner_covers_every_vector():
    assert run_corpus() == len(CORPUS["cases"])


def test_toml_minimal_documented_example():
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text()
    start = standard.index("manifest_version = 1")
    raw = standard[start : standard.index("```", start)].encode()
    assert read_manifest(raw)["id"] == "example.daily"


@pytest.mark.parametrize(
    "format,raw",
    [
        ("json", b"[" * 34 + b"0" + b"]" * 34),
        ("toml", b"a = " + b"[" * 34 + b"0" + b"]" * 34),
        ("json", b'"' + b"\\u0061" * 8193 + b'"'),
        ("json", b"[" + b"0," * MAX_COLLECTION + b"0]"),
        ("toml", b"a = [" + b"0," * MAX_COLLECTION + b"0]"),
        ("toml", b"a = nan"),
        ("toml", b"a = 2026-11-21T00:00:00Z"),
        ("json", b'"\\ud800"'),
        ("json", b"{} {}"),
    ],
)
def test_decode_budget_and_non_json_toml_values(format, raw):
    with pytest.raises(PluginValidationError):
        decode_document(raw, format=format, limit=INDEX_BYTES)


def test_exact_boundaries_and_duplicate_escaped_keys():
    assert decode_document(b'"' + b"a" * 8192 + b'"') == "a" * 8192
    assert len(decode_document(b"[" + b"0," * (MAX_COLLECTION - 1) + b"0]")) == MAX_COLLECTION
    with pytest.raises(PluginValidationError, match="duplicate"):
        decode_document(b'{"id":1,"\\u0069d":2}')
    with pytest.raises(PluginValidationError, match="document_limit"):
        decode_document(b" " * (64 * 1024 + 1))


def test_schema_numeric_equality_is_not_python_boolean_equality():
    validate_schema(1.0, {"type": "integer", "const": 1})
    with pytest.raises(PluginValidationError):
        validate_schema(True, {"const": 1})
    with pytest.raises(PluginValidationError):
        validate_schema([1, 1.0], {"uniqueItems": True})
    validate_schema([True, 1], {"uniqueItems": True})


@pytest.mark.parametrize("number", ["30.00000000000000001", "2.999999999999999999e1"])
@pytest.mark.parametrize("format", ["json", "toml"])
def test_receiver_integer_budget_uses_the_exact_token(format, number):
    if format == "json":
        text = (ROOT / "docs/plugins/examples/manifest-receiver.json").read_text()
        text = text.replace('"requests_per_minute": 30', f'"requests_per_minute": {number}')
    else:
        standard = (ROOT / "docs/plugins/STANDARD.md").read_text()
        start = standard.index("manifest_version = 1")
        text = (
            standard[start : standard.index("```", start)]
            + """

[[secrets]]
name = "receiver_token"
title = { tr = "Belirteç", en = "Token" }
min_length = 32

[[public_receivers]]
handler = "receive"
method = "POST"
path = "/webhooks/example-daily"
secret = "receiver_token"
max_body_bytes = 1024
"""
        )
        text = text.replace("secrets = false", "secrets = true")
        text = text.replace('extensions = ["routes"]', 'extensions = ["routes", "webhooks"]')
        text += f"requests_per_minute = {number}\n"
    assert number in text
    valid = read_manifest(text.replace(number, "3.0e1").encode(), format=format)
    assert valid.get("public_receivers", [])[0]["requests_per_minute"] == 30
    with pytest.raises(PluginValidationError, match="schema_type"):
        read_manifest(text.encode(), format=format)


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize("field", ["value", "default", "enum", "maximum"])
def test_nonfinite_settings_fail_revalidation(value, field):
    descriptor: dict[str, object] = {"type": "number"}
    if field != "value":
        descriptor[field] = [value] if field == "enum" else value
    schema = {"properties": {"threshold": descriptor}}
    with pytest.raises(PluginValidationError, match="non_finite_number"):
        validate_settings(schema, {"threshold": value} if field == "value" else {})


def test_manifest_settings_do_not_round_across_bounds(manifest):
    descriptor = manifest["settings_schema"]["properties"]["days"]
    descriptor.update(type="number", minimum=0, maximum=0.1, default=0.1)
    raw = json.dumps(manifest)
    parsed = read_manifest(raw.encode(), format="json")
    assert validate_settings(parsed.get("settings_schema", {}), {}) == {"days": 0.1}
    outside = raw.replace('"default": 0.1', '"default": 0.1000000000000000001')
    with pytest.raises(PluginValidationError, match="schema_numeric_bounds"):
        read_manifest(outside.encode(), format="json")
    unrepresentable = raw.replace('"maximum": 0.1', '"maximum": 0.1000000000000000001')
    with pytest.raises(PluginValidationError, match="setting_number_precision"):
        read_manifest(unrepresentable.encode(), format="json")


@pytest.mark.parametrize(
    "field,valid,invalid",
    [
        ("generation", "2", "2.00000000000000001"),
        ("owner_id", "17", "1.699999999999999999e1"),
        ("repository_id", "42", "42.00000000000000001"),
    ],
)
def test_registry_integers_preserve_token_precision(field, valid, invalid):
    text = (ROOT / "docs/plugins/examples/registry-index.json").read_text()
    prefix = f'"{field}": '
    assert prefix + valid in text
    integral = text.replace(prefix + valid, prefix + valid + ".0")
    assert read_index(integral.encode()) == read_index(text.encode())
    with pytest.raises(PluginValidationError, match="schema_type"):
        read_index(text.replace(prefix + valid, prefix + invalid).encode())


@pytest.mark.parametrize(
    "location", ["archive_digest", "commit", "revision_path", "revision_digest", "notice"]
)
def test_registry_pins_match_the_whole_string(index, location):
    entry = index["plugins"][0]
    release = entry["releases"][0]
    revision = release["migrations"][0]
    target, field = {
        "archive_digest": (release, "sha256"),
        "commit": (release, "commit"),
        "revision_path": (revision, "path"),
        "revision_digest": (revision, "sha256"),
        "notice": (entry["security_status"][0], "sha256"),
    }[location]
    target[field] += "\n"
    with pytest.raises(PluginValidationError, match="schema_pattern"):
        read_index(json.dumps(index).encode())


def test_identity_encoding_and_limits():
    assert sql_prefix("example.hook") == "plg_example__hook_"
    assert sql_prefix("ex-ample.da-ily") == "plg_ex_ample__da_ily_"
    unique_names(["ex-ample.daily", "example.da-ily"])
    with pytest.raises(PluginValidationError):
        unique_names(["example.daily", "example.daily"])
    with pytest.raises(PluginValidationError):
        unique_names(["example.daily"], {"example.daily": ["daily", "daily"]})
    assert len(sql_name("a" * 16 + "." + "b" * 16, "c" * 24)) == 63
    with pytest.raises(PluginValidationError):
        sql_name("a" * 16 + "." + "b" * 16, "c" * 25)
    with pytest.raises(PluginValidationError):
        tool_name("a" * 16 + "." + "b" * 16, "c" * 26)


def test_settings_defaults_requirements_and_secrets(manifest):
    schema = manifest["settings_schema"]
    assert validate_settings(schema, {}) == {"days": 7}
    manifest["secrets"] = [
        {
            "name": "token",
            "title": {"tr": "Anahtar", "en": "Key"},
            "min_length": 32,
            "required_for_activation": True,
        }
    ]
    manifest["permissions"]["secrets"] = True
    validate_manifest(manifest)
    assert configuration_requirements(manifest, {}, []).missing_secrets == ("token",)
    assert configuration_requirements(manifest, {}, ["token"]).ready
    del schema["properties"]["days"]["default"]
    assert configuration_requirements(manifest, {}, []).missing_settings == ("days",)
    with pytest.raises(PluginValidationError):
        validate_settings(schema, {})
    with pytest.raises(PluginValidationError):
        validate_settings(schema, {"days": 32})
    with pytest.raises(PluginValidationError):
        validate_settings(schema, {"days": 7, "extra": "value"})


@pytest.mark.parametrize(
    "change",
    [
        lambda x: x["secrets"].append(copy.deepcopy(x["secrets"][0])),
        lambda x: x["secrets"][0].update(name="days"),
        lambda x: x["permissions"].update(secrets=False),
        lambda x: x["settings_schema"]["properties"]["days"].update(minimum=40),
        lambda x: x["settings_schema"]["properties"]["days"].update(minLength=1),
        lambda x: x["frontend"].update(assets=["frontend/sub/../escape.js"]),
        lambda x: x.update(requires_packages=["pytest"]),
        lambda x: x.update(requires_packages=["HTTPX", "httpx"]),
    ],
)
def test_semantic_rejections(manifest, change):
    manifest["secrets"] = [
        {"name": "token", "title": {"tr": "Anahtar", "en": "Key"}, "min_length": 32}
    ]
    manifest["permissions"]["secrets"] = True
    change(manifest)
    with pytest.raises(PluginValidationError):
        validate_manifest(manifest)


def project(root, manifest):
    for path, text in {
        "healthos-plugin.toml": "# fixture bytes\n",
        "LICENSE": "MIT",
        "README.md": "Example",
        "PROVENANCE.md": "Original synthetic example",
        "daily_plugin/__init__.py": (
            "raise RuntimeError('must never execute')\ndef setup(ctx): pass\n"
        ),
        "frontend/main.js": 'import "./part.js";\nexport function mount(root, host) {}',
        "frontend/summary.js": "export const value = 1;",
        "frontend/style.css": ":host {color: red}",
        "locales/tr.json": '{"title":"Örnek"}',
        "locales/en.json": '{"title":"Example"}',
        "migrations/versions/p001_initial.py": "revision='p001'\ndown_revision=None\n"
        "def upgrade(): pass\ndef downgrade(): pass\n",
    }.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    return root


def test_non_executing_full_project_and_revision_hashes(tmp_path, manifest, index):
    root = project(tmp_path, manifest)
    release = index["plugins"][0]["releases"][0]
    release["migrations"] = migration_inventory(root, manifest["migrations"])
    validate_manifest(manifest, root=root, release=release)
    release["migrations"][0]["sha256"] = "0" * 64
    with pytest.raises(PluginValidationError, match="inventory_mismatch"):
        validate_manifest(manifest, root=root, release=release)


def test_symlinks_are_rejected(tmp_path, manifest):
    root = project(tmp_path, manifest)
    (root / "frontend/summary.js").unlink()
    (root / "frontend/summary.js").symlink_to(root / "frontend/main.js")
    with pytest.raises(PluginValidationError, match="symlink"):
        validate_manifest(manifest, root=root)


@pytest.mark.parametrize(
    "change",
    [
        lambda x: x["plugins"][0]["releases"].pop(),
        lambda x: x["plugins"][0]["releases"][0].update(sha256="0" * 64),
        lambda x: x["plugins"][0].update(security_status=[]),
        lambda x: x.update(plugins=[]),
    ],
)
def test_immutable_history_and_sticky_notices(index, change):
    previous = copy.deepcopy(index)
    change(index)
    with pytest.raises(PluginValidationError):
        validate_index(index, previous=previous)


def test_namespace_binding_and_per_release_historical_publisher(index):
    validate_index(index, namespace_owners={"example": 17})
    with pytest.raises(PluginValidationError, match="namespace"):
        validate_index(index, namespace_owners={"example": 18})
    entry = index["plugins"][0]
    entry["publisher"] = {
        "owner_id": 18,
        "repository_id": 42,
        "repository": "https://github.com/next-owner/healthos-daily",
    }
    entry["repository"] = entry["publisher"]["repository"]
    release = validate_entry(entry)["releases"][0]
    assert release_archive_url(release) == (
        f"https://codeload.github.com/example/healthos-daily/tar.gz/{release['commit']}"
    )


def test_artifact_is_reproducible_and_runs_outside_checkout(tmp_path):
    first, digest = build_checker(tmp_path / "first")
    second, second_digest = build_checker(tmp_path / "second")
    assert first.read_bytes() == second.read_bytes()
    assert digest == second_digest == hashlib.sha256(first.read_bytes()).hexdigest()
    with zipfile.ZipFile(first) as archive:
        assert (
            archive.read("plugin_validation.json")
            == (ROOT / "tests/fixtures/plugin_validation.json").read_bytes()
        )
        for kind, name in (
            ("manifest", "manifest.schema.json"),
            ("index", "registry-index.schema.json"),
        ):
            assert json.loads(archive.read("app/core/" + name)) == schema_document(kind)
        assert "pytest" not in json.loads(archive.read("app/core/runtime-packages.json"))
    completed = subprocess.run(
        [sys.executable, str(first), "--self-test"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(completed.stdout)["cases_passed"] == len(CORPUS["cases"])


def test_runtime_inventory_matches_frozen_runtime_graph():
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = {item["name"]: item for item in lock["package"]}
    pending, seen, expected = [("healthos", ())], set(), set()
    while pending:
        name, extras = pending.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        expected.add(name)
        item = packages[name]
        dependencies = list(item.get("dependencies", []))
        for extra in extras:
            dependencies.extend(item.get("optional-dependencies", {}).get(extra, []))
        pending.extend(
            (dependency["name"], tuple(dependency.get("extra", []))) for dependency in dependencies
        )
    from app.core.plugin_manifest import RUNTIME_DISTRIBUTIONS

    assert set(RUNTIME_DISTRIBUTIONS) == expected - {"healthos"}
    assert "httpx" in runtime_packages()
    assert not {"pytest", "ruff", "pyright", "aiosqlite", "respx"} & runtime_packages().keys()


def test_toml_array_trailing_comma_at_exact_collection_boundary():
    assert (
        len(decode_document(b"a=[" + b"0," * MAX_COLLECTION + b"]", format="toml")["a"])
        == MAX_COLLECTION
    )


@pytest.mark.parametrize(
    "case",
    [item for item in CORPUS["cases"] if "schema_valid" in item],
    ids=lambda case: case["name"],
)
def test_schema_vectors_independent_of_semantic_rules(case):
    value = json.loads(case_bytes(CORPUS, case))
    kind = case["kind"]
    root = schema_document("index" if kind == "entry" else kind)
    schema = root["$defs"]["entry"] if kind == "entry" else root
    if case["schema_valid"]:
        validate_schema(value, schema, root)
    else:
        with pytest.raises(PluginValidationError):
            validate_schema(value, schema, root)


@pytest.mark.parametrize("length", [127, 128, 129])
def test_publishable_version_fits_manifest_registry_and_storage(manifest, index, length):
    from sqlalchemy import String

    from app.core.plugin_versions import PluginVersion
    from app.models.plugins import PluginVersion as StoredRelease

    version = "0.1.0+" + "a" * (length - len("0.1.0+"))
    tag = "v" + version
    manifest["version"] = version
    entry = index["plugins"][0]
    entry["releases"][0].update(version=version, tag=tag)
    entry["security_status"][0]["replacement_version"] = version
    columns = StoredRelease.__table__.columns
    if length == 127:
        PluginVersion.parse(version)
        version_type, tag_type = columns.version.type, columns.tag.type
        assert isinstance(version_type, String) and version_type.length == len(version)
        assert isinstance(tag_type, String) and tag_type.length == len(tag)
        assert validate_manifest(manifest)["version"] == version
        assert validate_index(index)["plugins"][0]["releases"][0]["tag"] == tag
    else:
        with pytest.raises(ValueError, match="^invalid_plugin_version$"):
            PluginVersion.parse(version)
        with pytest.raises(PluginValidationError):
            validate_manifest(manifest)
        with pytest.raises(PluginValidationError):
            validate_index(index)


@pytest.mark.parametrize("field", ["version", "replacement_version"])
def test_notice_version_schemas_reject_unpublishable_lengths(field):
    schema = schema_document("index")
    notice_version = schema["$defs"]["notice"]["properties"][field]
    validate_schema("1.0.0+" + "a" * 121, notice_version, schema)
    with pytest.raises(PluginValidationError):
        validate_schema("1.0.0+" + "a" * 122, notice_version, schema)


def test_public_receiver_retains_ownership_and_never_requires_disabled_secret():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    assert configuration_requirements(manifest, {}, []).ready
    validate_manifest(manifest)
    with pytest.raises(PluginValidationError, match="owner"):
        validate_manifest(manifest, receiver_owners={"/webhooks/example-hook": "other.owner"})


def test_manifests_cannot_claim_the_core_apple_identity_or_path():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    former = {**manifest, "id": "m3rgen.apple", "public_receivers": []}
    with pytest.raises(PluginValidationError, match="^reserved_plugin_id$"):
        validate_manifest(former)
    manifest["public_receivers"][0]["path"] = "/webhooks/apple-health"
    with pytest.raises(PluginValidationError, match="^reserved_receiver_path$"):
        validate_manifest(manifest, receiver_owners={"/webhooks/apple-health": manifest["id"]})


def test_removed_receiver_paths_cannot_be_claimed_by_another_plugin():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    manifest["id"] = "example.other"
    manifest["public_receivers"][0]["path"] = "/webhooks/retained"
    owners = {"/webhooks/retained": "example.original"}
    with pytest.raises(PluginValidationError, match="owner"):
        validate_manifest(manifest, receiver_owners=owners)
    owners["/webhooks/retained"] = manifest["id"]
    validate_manifest(manifest, receiver_owners=owners)


def test_receiver_settings_defaults_integer_boundaries_and_disabled_secret():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    validate_manifest(manifest)
    schema = manifest["settings_schema"]
    defaults = validate_settings(schema, {})
    assert defaults == {
        "receiver_enabled": False,
        "receiver_max_body_bytes": 33554432,
        "receiver_requests_per_minute": 30,
    }
    for name, field in schema["properties"].items():
        if field["type"] == "boolean":
            invalid_values = [0, "false"]
        else:
            for valid in (field["minimum"], field["maximum"]):
                assert validate_settings(schema, {name: valid})[name] == valid
            invalid_values = [field["minimum"] - 1, field["maximum"] + 1, True, 1.5]
        for value in invalid_values:
            with pytest.raises(PluginValidationError):
                validate_settings(schema, {name: value})


@pytest.mark.parametrize("field", ["handler", "secret", "path"])
@pytest.mark.parametrize("suffix", ["\n", "\r", "\r\n", "\u2028", "\u2029", "\nx"])
def test_receiver_identifiers_and_paths_match_the_entire_string(field, suffix):
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    manifest["public_receivers"][0][field] += suffix
    with pytest.raises(PluginValidationError, match="schema_pattern"):
        validate_schema(manifest, schema_document("manifest"))
    with pytest.raises(PluginValidationError):
        validate_manifest(manifest)
    with pytest.raises(PluginValidationError, match="invalid_receiver_" + field):
        validate_public_receivers(manifest)


def test_receiver_secret_declaration_cannot_include_a_trailing_newline():
    manifest = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    manifest["secrets"][0]["name"] += "\n"
    manifest["public_receivers"][0]["secret"] += "\n"
    with pytest.raises(PluginValidationError, match="schema_pattern"):
        validate_schema(manifest, schema_document("manifest"))
    with pytest.raises(PluginValidationError):
        validate_manifest(manifest)


@pytest.mark.parametrize(
    "reader,validator", [(read_manifest, validate_manifest), (read_index, validate_index)]
)
def test_document_reader_options_preserve_the_typed_validator_contract(reader, validator):
    parameters = inspect.signature(reader).parameters
    assert all(
        parameter.annotation is not inspect.Parameter.empty for parameter in parameters.values()
    )

    options = {
        name
        for name, parameter in parameters.items()
        if parameter.kind in {inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.VAR_KEYWORD}
    }
    assert options - {"format"} == set(inspect.signature(validator).parameters) - {"value"}

    def keyword_options(function):
        result = set()
        hints = get_type_hints(function)
        for name, parameter in inspect.signature(function).parameters.items():
            if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
                result.add(name)
            elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
                contract = get_args(hints[name])[0]
                result.update(get_type_hints(contract))
        return result

    assert keyword_options(reader) - {"format"} == keyword_options(validator)


def test_manifest_reader_forwards_retained_receiver_ownership():
    raw = (ROOT / "docs/plugins/examples/manifest-receiver.json").read_bytes()
    with pytest.raises(PluginValidationError, match="receiver_owner_mismatch"):
        read_manifest(raw, format="json", receiver_owners={"/webhooks/example-hook": "other.owner"})


@pytest.mark.parametrize("optimize", [False, True])
def test_repository_rejection_survives_python_optimization(optimize):
    program = (
        "from app.core.plugin_paths import repository_coordinates\n"
        "from app.core.plugin_validation import PluginValidationError\n"
        "if repository_coordinates('https://github.com/example/plugin') != ('example', 'plugin'):\n"
        "    raise RuntimeError('valid repository rejected')\n"
        "try:\n"
        "    repository_coordinates('invalid')\n"
        "except PluginValidationError as error:\n"
        "    if str(error) != 'invalid_repository':\n"
        "        raise\n"
        "else:\n"
        "    raise RuntimeError('invalid repository accepted')\n"
    )
    result = subprocess.run(
        [sys.executable, *(["-O"] if optimize else []), "-c", program],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_path_checks_use_explicit_guards_instead_of_optimization_sensitive_asserts():
    tree = ast.parse((ROOT / "app/core/plugin_paths.py").read_text())
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))


@pytest.mark.parametrize("location", ["manifest", "entry", "publisher", "release"])
@pytest.mark.parametrize("length", [512, 513, 527])
def test_repository_coordinates_fit_immutable_receipt_before_consent(
    manifest, index, location, length
):
    prefix = "https://github.com/example/"
    repository = prefix + "r" * (length - len(prefix))
    if location == "manifest":
        manifest["repository"] = repository
        checker, document = validate_manifest, manifest
    else:
        entry = index["plugins"][0]
        if location == "entry":
            entry["repository"] = entry["publisher"]["repository"] = repository
        elif location == "publisher":
            entry["publisher"]["repository"] = entry["repository"] = repository
        else:
            release = entry["releases"][0]
            release["publisher"]["repository"] = repository
        checker, document = validate_entry, entry
    if length <= 512:
        checker(document)
    else:
        with pytest.raises(PluginValidationError):
            checker(document)


@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("kind", ["fifo", "symlink", "oversized"])
def test_checker_rejects_unsafe_inputs_without_blocking(tmp_path, packaged, kind):
    from app.core.plugin_validation import INDEX_BYTES

    candidate = tmp_path / "input.json"
    if kind == "fifo":
        os.mkfifo(candidate)
    elif kind == "symlink":
        candidate.symlink_to(ROOT / "docs/plugins/examples/manifest.json")
    else:
        with candidate.open("wb") as stream:
            stream.truncate(INDEX_BYTES + 1)
    checker = (
        build_checker(tmp_path / "checker")[0]
        if packaged
        else ROOT / "scripts/package_plugin_checker.py"
    )
    completed = subprocess.run(
        [sys.executable, str(checker), str(candidate)],
        capture_output=True,
        text=True,
        timeout=3,
        cwd=tmp_path,
        check=False,
    )
    assert completed.returncode == 1, completed.stderr
    assert json.loads(completed.stdout) == {"valid": False, "error": "plugin_check_failed"}


@pytest.mark.parametrize("replacement", ["fifo", "symlink", "oversized"])
def test_checker_opens_pinned_regular_bounded_inputs(tmp_path, monkeypatch, replacement):
    from app.core import plugin_paths

    candidate = tmp_path / "input.json"
    candidate.write_bytes(b"{}")
    original_open = os.open

    def replaced_open(path, flags, *args, dir_fd=None):
        if path != candidate.name:
            return original_open(path, flags, *args, dir_fd=dir_fd)
        assert dir_fd is not None
        candidate.unlink()
        if replacement == "fifo":
            os.mkfifo(candidate)
        elif replacement == "symlink":
            candidate.symlink_to(ROOT / "docs/plugins/examples/manifest.json")
        else:
            candidate.write_bytes(b"x" * 17)
        assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
        return original_open(path, flags, *args, dir_fd=dir_fd)

    monkeypatch.setattr(plugin_paths.os, "open", replaced_open)
    with pytest.raises((OSError, PluginValidationError)):
        plugin_paths.read_regular_file(candidate, 16)


@pytest.mark.parametrize("function", [read_manifest, validate_manifest])
def test_manifest_entry_points_remain_below_the_signature_budget(function):
    explicit = [
        parameter
        for parameter in inspect.signature(function).parameters.values()
        if parameter.kind not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
    ]
    assert len(explicit) < 7


@pytest.mark.parametrize("reader", [False, True])
def test_manifest_deadline_and_ownership_constraints_remain_fail_closed(reader):
    value = json.loads((ROOT / "docs/plugins/examples/manifest-receiver.json").read_text())
    function, argument = (
        (read_manifest, json.dumps(value).encode()) if reader else (validate_manifest, value)
    )
    with pytest.raises(TypeError, match="unknown_manifest_constraint"):
        invalid_call = cast(Callable[..., object], function)
        invalid_call(argument, **({"format": "json"} if reader else {}), unexpected=True)


@pytest.mark.parametrize("reader", [False, True])
def test_manifest_entry_points_forward_the_extraction_deadline(tmp_path, manifest, reader):
    root = project(tmp_path, manifest)
    with pytest.raises(PluginValidationError, match="document_deadline"):
        if reader:
            read_manifest(json.dumps(manifest).encode(), format="json", root=root, deadline=0)
        else:
            validate_manifest(manifest, root=root, deadline=0)


@pytest.mark.parametrize("change", ["remove", "add", "move", "wrong_directory"])
def test_release_binds_exact_revision_paths(tmp_path, manifest, index, change):
    root = project(tmp_path, manifest)
    release = index["plugins"][0]["releases"][0]
    release["migrations"] = migration_inventory(root, manifest["migrations"])
    original = root / release["migrations"][0]["path"]
    if change == "remove":
        original.unlink()
    elif change == "add":
        original.with_name("extra.py").write_bytes(b"This is not Python.")
    elif change == "move":
        original.rename(original.with_name("renamed.py"))
    else:
        release["migrations"][0]["path"] = "different/revision.py"
    with pytest.raises(PluginValidationError, match="migration"):
        validate_manifest(manifest, root=root, release=release)


@pytest.mark.parametrize(
    "path",
    [
        "frontend/main.js",
        "frontend/style.css",
        "frontend/summary.js",
        "locales/tr.json",
        "daily_plugin/__init__.py",
        "LICENSE",
    ],
)
def test_preflight_requires_every_declared_regular_file(tmp_path, manifest, path):
    root = project(tmp_path, manifest)
    (root / path).unlink()
    with pytest.raises(PluginValidationError, match="missing"):
        validate_manifest(manifest, root=root)


def test_dynamic_sources_and_unlisted_assets_are_data(tmp_path, manifest):
    root = project(tmp_path, manifest)
    (root / "frontend/main.js").write_text("import('./' + name);")
    (root / "frontend/style.css").write_text("body { background: image-set(var(--image)); }")
    (root / "migrations/versions/p001_initial.py").write_bytes(b"not valid Python !")
    (root / "daily_plugin/__init__.py").write_text("raise RuntimeError('must not execute')")
    assert validate_manifest(manifest, root=root)["id"] == "example.daily"
    from app.core.plugin_paths import frontend_assets

    manifest["frontend"].pop("assets")
    checked = validate_manifest(manifest, root=root)
    assert "frontend" in checked
    assert frontend_assets(checked["frontend"]) == {
        "frontend/main.js",
        "frontend/style.css",
    }
    (root / "locales/en.json").write_text('{"other":"wrong"}')
    with pytest.raises(PluginValidationError, match="locale_key_mismatch"):
        validate_manifest(manifest, root=root)


@pytest.mark.parametrize("field", ["version", "tag", "publisher", "compatibility", "plugin_id"])
def test_preflight_rejects_mismatched_consent_fields(manifest, index, field):
    release = index["plugins"][0]["releases"][0]
    plugin_id = manifest["id"]
    if field == "plugin_id":
        plugin_id = "example.other"
    elif field == "publisher":
        release[field]["repository"] = "https://github.com/other/repo"
    elif field == "compatibility":
        release[field]["healthos_min"] = "0.2.0"
    else:
        release[field] += "9"
    with pytest.raises(PluginValidationError, match="mismatch"):
        validate_manifest(manifest, release=release, plugin_id=plugin_id)


def test_decode_tree_rejects_aggregate_nodes_and_recursion():
    branch = b"[" + b",".join([b"{}"] * (MAX_COLLECTION - 1)) + b"]"
    raw = b"[" + b",".join([branch] * 12) + b"]"
    with pytest.raises(PluginValidationError, match="node_limit"):
        decode_document(raw, limit=INDEX_BYTES)
    with pytest.raises(PluginValidationError, match="^(depth_limit|document_worker_limit)$"):
        decode_document(b"[" * 3000 + b"0" + b"]" * 3000)


async def test_catalog_worker_deadline_kills_child_and_redacts_diagnostic(monkeypatch, tmp_path):
    from app.core import plugin_validation
    from app.services.operations.plugin_catalog import PluginCatalog

    bootstrap = """
import sys
import time
sys.path.insert(0, sys.argv[1])
from app.core import plugin_validation as validation

def stalled_decode(raw, format):
    with open(sys.argv[3], 'w') as marker:
        marker.write('decoding')
    time.sleep(30)

validation.decode_tree = stalled_decode
validation.document_worker()
"""
    original = subprocess.Popen
    children = []
    marker = tmp_path / "decoder-entered"

    def spawn(command, **kwargs):
        child = original([*command[:3], bootstrap, *command[4:], str(marker)], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(plugin_validation, "DOCUMENT_SECONDS", 2)
    monkeypatch.setattr(plugin_validation.subprocess, "Popen", spawn)
    registry = (ROOT / "docs/plugins/examples/registry-index.json").read_bytes()
    (tmp_path / "index.json").write_bytes(registry)
    store = AsyncMock()
    store.read.return_value = None
    catalog = PluginCatalog(tmp_path.resolve(), store)
    with pytest.raises(PluginValidationError, match="^document_deadline$") as failure:
        await catalog.refresh()
    diagnostic = "".join(traceback.format_exception(failure.value))
    assert "TimeoutExpired" not in diagnostic
    assert str(marker) not in diagnostic
    assert sys.executable not in diagnostic
    assert marker.read_text() == "decoding"
    assert len(children) == 1 and children[0].poll() is not None
    store.accept.assert_not_awaited()


@pytest.mark.parametrize("worker_failure", [False, True])
def test_packaged_checker_reports_only_safe_code(tmp_path, worker_failure):
    artifact = build_checker(tmp_path / "artifact")[0]
    if worker_failure:
        with zipfile.ZipFile(artifact) as original:
            files = {name: original.read(name) for name in original.namelist()}
        module = "app/core/plugin_validation.py"
        source = files[module].replace(
            b"def document_worker() -> None:",
            b"def document_worker() -> None:\n"
            b"    print('synthetic private path', file=sys.stderr)\n"
            b"    raise RuntimeError('synthetic health values')",
        )
        with zipfile.ZipFile(artifact, "w") as changed:
            for name, data in files.items():
                changed.writestr(name, source if name == module else data)
    manifest = tmp_path / "private_input.json"
    malformed = b'{"header":"mock-token","url":"https://mock:secret' + bytes([64])
    malformed += b'example.org/","health":"synthetic-value",}'
    manifest.write_bytes(b"{}" if worker_failure else malformed)
    result = subprocess.run(
        [sys.executable, str(artifact), str(manifest)],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=8,
    )
    assert result.returncode == 1
    assert result.stderr == b""
    assert json.loads(result.stdout) == {"valid": False, "error": "plugin_check_failed"}


def test_shared_corpus_fits_the_publication_data_budget():
    from scripts.github_snapshot_checks import DEFAULT_DATA_JSON_LIMIT

    assert (
        ROOT / "tests/fixtures/plugin_validation.json"
    ).stat().st_size <= DEFAULT_DATA_JSON_LIMIT


@pytest.mark.parametrize("path", ["frontend/summary.svg", "frontend/Main.js", "other/main.js"])
def test_asset_type_containment_and_case_collisions(manifest, path):
    manifest["frontend"]["assets"].append(path)
    with pytest.raises(PluginValidationError):
        validate_manifest(manifest)


def test_frontend_union_counts_all_distinct_paths(manifest):
    frontend = manifest["frontend"]
    frontend["assets"] = [f"frontend/extra{index}.js" for index in range(510)]
    validate_manifest(manifest)
    frontend["assets"].append(frontend["module"])
    validate_manifest(manifest)
    frontend["assets"].append("frontend/over-limit.js")
    with pytest.raises(PluginValidationError, match="asset_collision_or_limit"):
        validate_manifest(manifest)


def test_locale_reserved_key_is_refused(tmp_path, manifest):
    root = project(tmp_path, manifest)
    for locale in ("tr", "en"):
        (root / f"locales/{locale}.json").write_text('{"__proto__":"value"}')
    with pytest.raises(PluginValidationError, match="reserved_locale_key"):
        validate_manifest(manifest, root=root)


def test_migration_path_cannot_be_pinned_twice(index):
    files = index["plugins"][0]["releases"][0]["migrations"]
    files.append({**files[0], "sha256": "4" * 64})
    with pytest.raises(PluginValidationError, match="duplicate_migration_path"):
        validate_index(index)


@pytest.mark.parametrize("case", ["output", "invalid_code"])
def test_decoder_rejects_oversized_or_unexpected_worker_output(monkeypatch, case):
    from app.core import plugin_validation

    command = {
        "output": "print('x' * 129)",
        "invalid_code": "print('[false, \"private worker error\"]')",
    }[case]
    spawn = subprocess.Popen
    monkeypatch.setattr(plugin_validation, "DOCUMENT_OUTPUT_BYTES", 128)
    monkeypatch.setattr(
        plugin_validation.subprocess,
        "Popen",
        lambda _, **kwargs: spawn([sys.executable, "-I", "-c", command], **kwargs),
    )
    with pytest.raises(PluginValidationError, match="^document_worker_(limit|failed)$"):
        decode_document(b"{}")


@pytest.mark.parametrize("allocate", [False, True], ids=["valid-input", "oversized-allocation"])
def test_decoder_enforces_worker_memory_budget(monkeypatch, tmp_path, allocate):
    from app.core import plugin_validation

    spawn = subprocess.Popen
    bootstrap = """
import sys
sys.path.insert(0, sys.argv[1])
from app.core import plugin_validation as validation

decode_tree = validation.decode_tree

def inspect_decode(raw, format):
    limit = 256 * 1024 * 1024
    limits = validation.resource
    if sys.platform == 'linux' and limits.getrlimit(limits.RLIMIT_AS) != (limit, limit):
        raise RuntimeError('hard limit absent')
    if limits.getrlimit(limits.RLIMIT_CPU) != (3, 3):
        raise RuntimeError('CPU limit absent')
    output = validation.DOCUMENT_OUTPUT_BYTES
    if limits.getrlimit(limits.RLIMIT_FSIZE) != (output, output):
        raise RuntimeError('output limit absent')
    with open(sys.argv[3], 'w') as marker:
        marker.write('decoding')
    if sys.argv[4] == 'False':
        return decode_tree(raw, format)
    allocation = bytearray(257 * 1024 * 1024)
    if sys.platform == 'linux':
        raise RuntimeError('oversized allocation succeeded')
    # Commit the pages so the native resident-memory check observes the allocation.
    allocation[::4096] = b'x' * (len(allocation) // 4096)
    return decode_tree(raw, format)

validation.decode_tree = inspect_decode
validation.document_worker()
"""
    marker = tmp_path / "decoder-entered"
    monkeypatch.setattr(
        plugin_validation.subprocess,
        "Popen",
        lambda cmd, **kwargs: spawn(
            [*cmd[:3], bootstrap, *cmd[4:], str(marker), str(allocate)], **kwargs
        ),
    )
    if allocate:
        with pytest.raises(PluginValidationError, match="^document_worker_limit$"):
            decode_document(b"{}")
    else:
        assert decode_document(b'{"bounded":true}') == {"bounded": True}
    assert marker.read_text() == "decoding"


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux document worker resident-memory accounting"
)
def test_linux_document_memory_budget_excludes_parent_peak():
    script = """
import resource

from app.core.plugin_validation import DOCUMENT_MEMORY_BYTES, decode_document

memory = bytearray(DOCUMENT_MEMORY_BYTES + 32 * 1024**2)
for offset in range(0, len(memory), resource.getpagesize()):
    memory[offset] = 1
assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024 > DOCUMENT_MEMORY_BYTES
del memory
assert decode_document(b'{"bounded":true}') == {"bounded": True}
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("failure", ["refused", "ignored"])
def test_linux_document_refuses_input_without_kernel_memory_limit(monkeypatch, failure):
    from app.core import plugin_validation

    spawn = subprocess.Popen
    bootstrap = """
import sys
sys.path.insert(0, sys.argv[1])
from app.core import plugin_validation as validation

setrlimit = validation.resource.setrlimit

def reject_memory_limit(kind, limits):
    if kind == validation.resource.RLIMIT_AS:
        if sys.argv[3] == 'refused':
            raise ValueError('kernel refused the memory limit')
        return
    setrlimit(kind, limits)

validation.resource.setrlimit = reject_memory_limit
sys.platform = 'linux'
sys.stdin = None
validation.document_worker()
"""
    monkeypatch.setattr(
        plugin_validation.subprocess,
        "Popen",
        lambda cmd, **kwargs: spawn([*cmd[:3], bootstrap, *cmd[4:], failure], **kwargs),
    )
    with pytest.raises(PluginValidationError, match="^document_worker_limit$"):
        decode_document(b"{}")


@pytest.mark.parametrize("data_limit_available", [False, True])
def test_macos_document_uses_available_worker_limits(monkeypatch, data_limit_available):
    from app.core import plugin_validation

    spawn = subprocess.Popen
    bootstrap = """
import sys
sys.path.insert(0, sys.argv[1])
from app.core import plugin_validation as validation

limits = validation.resource
setrlimit, getrlimit = limits.setrlimit, limits.getrlimit
decode_tree = validation.decode_tree
attempts, applied = [], {}

def set_limit(kind, ceiling):
    attempts.append(kind)
    if kind == limits.RLIMIT_AS or (kind == limits.RLIMIT_DATA and sys.argv[3] == 'False'):
        raise ValueError('unsupported memory ceiling')
    if kind == limits.RLIMIT_DATA:
        applied[kind] = ceiling
    else:
        setrlimit(kind, ceiling)

def inspect_decode(raw, format):
    if attempts != [limits.RLIMIT_CPU, limits.RLIMIT_FSIZE, limits.RLIMIT_AS, limits.RLIMIT_DATA]:
        raise RuntimeError('limits not attempted before decoding')
    if sys.argv[3] == 'True':
        ceiling = validation.DOCUMENT_MEMORY_BYTES
        if applied != {limits.RLIMIT_DATA: (ceiling, ceiling)}:
            raise RuntimeError('data ceiling absent')
    return decode_tree(raw, format)

sys.platform = 'darwin'
limits.setrlimit = set_limit
limits.getrlimit = lambda kind: applied.get(kind, getrlimit(kind))
validation.decode_tree = inspect_decode
validation.document_worker()
"""
    monkeypatch.setattr(
        plugin_validation.subprocess,
        "Popen",
        lambda cmd, **kwargs: spawn(
            [*cmd[:3], bootstrap, *cmd[4:], str(data_limit_available)], **kwargs
        ),
    )
    assert decode_document(b'{"bounded":true}') == {"bounded": True}


def test_checker_holds_one_directory_for_manifest_and_supporting_files(tmp_path, monkeypatch):
    from app.core.plugin_paths import read_project_file
    from scripts import package_plugin_checker as checker

    root = tmp_path / "project"
    root.mkdir()
    (root / "healthos-plugin.toml").write_bytes(b"# fixture")
    (root / "LICENSE").write_bytes(b"MIT")

    def inspect(raw, kind, format, project):
        assert (raw, kind, format) == (b"# fixture", "manifest", "toml")
        root.rename(tmp_path / "moved")
        assert read_project_file(project, "LICENSE", 3) == b"MIT"

    monkeypatch.setattr(checker, "check", inspect)
    checker.check_input(root, "manifest")


def test_migration_inventory_reads_from_enumerated_directory(tmp_path, monkeypatch):
    from app.core import plugin_paths

    revisions = tmp_path / "migrations" / "versions"
    revisions.mkdir(parents=True)
    (revisions / "first.py").write_bytes(b"# first")
    identity = revisions.stat()
    scan = os.scandir

    def scan_directory(directory):
        assert isinstance(directory, int)
        if os.path.samestat(os.fstat(directory), identity):
            revisions.rename(tmp_path / "moved")
        return scan(directory)

    monkeypatch.setattr(plugin_paths.os, "scandir", scan_directory)
    assert migration_inventory(tmp_path, {"directory": "migrations"}) == [
        {"path": "migrations/versions/first.py", "sha256": hashlib.sha256(b"# first").hexdigest()}
    ]


def test_missing_project_root_returns_public_checker_error(tmp_path, manifest):
    with pytest.raises(PluginValidationError, match="^missing_or_unreadable_file$") as error:
        validate_manifest(manifest, root=tmp_path / "missing")
    assert error.value.__suppress_context__


@pytest.mark.parametrize("target", [None, "private/tmp", "/private/tmp", "unrelated"])
def test_macos_system_alias_requires_the_expected_filesystem_target(monkeypatch, target):
    from app.core import plugin_paths

    def readlink(path):
        assert path == Path("/tmp")
        if target is None:
            raise OSError("ordinary directory")
        return target

    monkeypatch.setattr(plugin_paths.sys, "platform", "darwin")
    monkeypatch.setattr(plugin_paths.os, "readlink", readlink)
    parts = ("tmp", "fixture")
    expected = ("private", *parts) if target in {"private/tmp", "/private/tmp"} else parts
    assert plugin_paths.system_directory_parts("/", parts) == expected
