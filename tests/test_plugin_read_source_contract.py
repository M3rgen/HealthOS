"""Approved-source declarations agree across the checker and verified preflight."""

import asyncio
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from support.plugin_read_source import (
    BASE,
    ID,
    MANIFEST,
    OLD_MANIFEST,
    RELEASE,
    Network,
    bound,
    seed,
)

from app.core import plugin_sdk
from app.core.plugin_manifest import read_manifest
from app.core.plugin_release_changes import release_changes
from app.core.plugin_validation import PluginValidationError
from app.services.operations.plugin_read_sources import PluginReadSources, ReadSourceRevision
from scripts.package_plugin_checker import build_checker, case_bytes
from tests.test_plugin_api import management_site
from tests.test_plugin_release_changes_api import review
from tests.test_plugin_state import storage as storage

EXAMPLE_PUBLISHER = {"owner_id": 17, "repository_id": 42, "repository": "example"}


async def test_old_manifest_remains_offline(storage, tmp_path):
    async with management_site(*storage, tmp_path, manifest=OLD_MANIFEST) as site:
        result = await review(site, "0.1.0")
        assert result.status_code == 200 and "read_source" not in result.json()["manifest"]
        assert "read_source" not in release_changes(
            read_manifest(OLD_MANIFEST),
            read_manifest(OLD_MANIFEST),
            EXAMPLE_PUBLISHER,
            EXAMPLE_PUBLISHER,
        )
        await seed(storage[0], OLD_MANIFEST)
        sources = PluginReadSources(storage[0], tmp_path / "legacy-secrets")
        network = Network()
        sources.deployment = network.deployment()
        with pytest.raises(ValueError, match="read_source_not_found"):
            await sources.save(ID, ReadSourceRevision(0, RELEASE, BASE))
        assert await bound(sources) is None and not network.resolves and not network.requests


def check_packaged_corpus(tmp_path):
    project = tmp_path / "package"
    project.mkdir()
    (project / "healthos-plugin.toml").write_bytes(MANIFEST)
    (project / "daily_plugin.py").write_text("def setup(ctx): pass\n")
    for filename in ("LICENSE", "README.md", "PROVENANCE.md"):
        (project / filename).write_text("Synthetic package\n")
    checker, _ = build_checker(tmp_path / "checker")
    assert read_manifest(MANIFEST, root=project)["read_source"]["name"] == "intervals"
    assert subprocess.run([sys.executable, checker, project], capture_output=True).returncode == 0
    corpus = json.loads(Path("tests/fixtures/plugin_validation.json").read_bytes())
    for case in corpus["cases"]:
        if not case["name"].startswith("read-source-"):
            continue
        raw = case_bytes(corpus, case)
        path = tmp_path / (case["name"] + ".json")
        path.write_bytes(raw)
        result = subprocess.run([sys.executable, checker, path], capture_output=True)
        assert result.returncode == (0 if case["valid"] else 1), result.stdout
        if case["valid"]:
            assert read_manifest(raw, format="json")["read_source"]["secret"] == "source_token"
        else:
            with pytest.raises(PluginValidationError):
                read_manifest(raw, format="json")


async def test_manifest_checker_and_registry_corpus_agree(storage, tmp_path):
    await asyncio.to_thread(check_packaged_corpus, tmp_path)
    async with management_site(*storage, tmp_path, manifest=MANIFEST) as site:
        result = await review(site, "0.1.0")
        assert result.status_code == 200, result.text
        assert result.json()["manifest"]["read_source"] == read_manifest(MANIFEST)["read_source"]
        assert result.json()["requirements"]["missing_secrets"] == []


def test_candidate_diff_reports_added_changed_removed():
    old, new = read_manifest(OLD_MANIFEST), read_manifest(MANIFEST)
    changed = deepcopy(new)
    changed["read_source"]["purpose"]["en"] = "Read synthetic shifts"
    for before, after in ((old, new), (new, changed), (new, old), (new, new)):
        delta = release_changes(before, after, EXAMPLE_PUBLISHER, EXAMPLE_PUBLISHER)
        assert delta["read_source"] == {
            "before": before.get("read_source"),
            "after": after.get("read_source"),
            "changed": before.get("read_source") != after.get("read_source"),
        }
        assert "https://" not in json.dumps(delta["read_source"])


def test_tool_only_source_requires_a_registered_read_effect():
    manifest = read_manifest(MANIFEST.replace(b'["routes"]', b'["umay_tools"]'))

    async def sample(call, arguments):
        return {}

    registration = plugin_sdk.Registration("umay_tools", "sample", sample, effect="write")
    with pytest.raises(PluginValidationError, match="read_source_permissions"):
        plugin_sdk.validate_registrations(manifest, [registration])
    plugin_sdk.validate_registrations(
        manifest, [plugin_sdk.Registration("umay_tools", "sample", sample, effect="read")]
    )
