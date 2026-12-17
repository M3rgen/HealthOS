"""Preflight compares durable SQLite evidence to the verified local archive."""

import hashlib
from copy import deepcopy

import pytest

from app.models.plugins import InstalledPlugin, PluginVersion
from tests.test_plugin_api import ID, OWNER, install, management_site
from tests.test_plugin_api import site as site
from tests.test_plugin_archives import MANIFEST, archive_bytes, member
from tests.test_plugin_catalog import encoded
from tests.test_plugin_state import storage as storage


async def review(site, version):
    return await site.client.post(OWNER + "/preflight", json={"version": version})


async def close_review(site, evidence):
    response = await site.client.delete(
        OWNER + "/preflight", headers={"X-HealthOS-Candidate": evidence["handle"]}
    )
    assert response.status_code == 200, response.text


def publish(site, version, manifest, *, migration=None):
    files, pins = [], []
    if migration is not None:
        path = "migrations/versions/sample.py"
        files.append(member("repository/" + path, migration))
        pins.append({"path": path, "sha256": hashlib.sha256(migration).hexdigest()})
    archive = archive_bytes(*files, manifest=manifest)
    digest = hashlib.sha256(archive).hexdigest()
    (site.index.parent / "archives" / (digest + ".tar.gz")).write_bytes(archive)
    releases = site.doc["plugins"][0]["releases"]
    release = deepcopy(releases[0])
    release.update(
        version=version, tag="v" + version, commit="b" * 40, sha256=digest, migrations=pins
    )
    releases.insert(0 if version == "0.2.0" else len(releases), release)
    site.doc["generation"] += 1
    site.index.write_bytes(encoded(site.doc))


async def seed_installed(sessions, evidence, damage=None):
    version = evidence["manifest"]["version"]
    async with sessions.begin() as db:
        db.add(
            InstalledPlugin(
                id=ID,
                registry_identity=evidence["registry_identity"],
                state="active",
                enabled=True,
                current_version=version,
                desired_version=version,
            )
        )
        await db.flush()
        if damage == "missing":
            return
        db.add(
            PluginVersion(
                plugin_id=ID,
                version=version,
                repository=evidence["publisher"]["repository"],
                tag=evidence["tag"],
                commit=evidence["commit"],
                archive_sha256=evidence["archive_sha256"],
                manifest_sha256=evidence["manifest_sha256"],
                migrations=[],
                directory_generation=evidence["snapshot_generation"],
                checker_version="fixture",
                manifest={"version": version}
                if damage == "invalid_manifest"
                else evidence["manifest"],
                publisher={} if damage == "invalid_publisher" else evidence["publisher"],
            )
        )


async def test_preflight_compares_installed_and_candidate_declarations(storage, tmp_path):
    async with management_site(*storage, tmp_path, manifest=MANIFEST) as site:
        first = await review(site, "0.1.0")
        assert first.status_code == 200, first.text
        assert first.json()["changes"] is None
        sessions, _ = storage
        await seed_installed(sessions, first.json())
        await close_review(site, first.json())
        same = await review(site, "0.1.0")
        assert same.status_code == 200, same.text
        assert same.json()["changes"] is None
        await close_review(site, same.json())
        installed = await site.client.get(OWNER + "/releases/0.1.0")
        assert installed.json()["manifest"]["permissions"]["outbound_hosts"] == []

        candidate = (
            MANIFEST.replace(b"0.1.0", b"0.2.0")
            .replace(b"secrets = false", b"secrets = true")
            .replace(b"outbound_hosts = []", b'outbound_hosts = ["summary.example"]')
            + b'\n[migrations]\ndirectory = "migrations"\nhead = "sample_head"\n'
        )
        publish(
            site, "0.2.0", candidate, migration=b"revision = 'sample_head'\ndown_revision = None\n"
        )
        response = await review(site, "0.2.0")
        assert response.status_code == 200, response.text
        details = response.json()
        assert details["manifest"]["permissions"]["outbound_hosts"] == ["summary.example"]
        changes = details["changes"]
        assert (changes["from_version"], changes["to_version"], changes["direction"]) == (
            "0.1.0",
            "0.2.0",
            "upgrade",
        )
        assert changes["outbound_hosts"] == {"added": ["summary.example"], "removed": []}
        assert changes["secrets"] == {"before": False, "after": True, "changed": True}
        assert changes["migration_head"] == {
            "before": None,
            "after": "sample_head",
            "changed": True,
        }
        assert changes["adds_migrations"] is True
        await close_review(site, details)

        async with sessions.begin() as db:
            row = await db.get(InstalledPlugin, ID)
            row.state = "removed"
            row.enabled = False
        removed = await review(site, "0.2.0")
        assert removed.status_code == 200, removed.text
        assert removed.json()["changes"] is None


@pytest.mark.parametrize("damage", ["missing", "invalid_manifest", "invalid_publisher"])
async def test_preflight_rejects_unreadable_installed_declarations(site, storage, damage):
    first = await review(site, "0.1.0")
    assert first.status_code == 200, first.text
    sessions, _ = storage
    await seed_installed(sessions, first.json(), damage)
    publish(site, "0.2.0", MANIFEST.replace(b"0.1.0", b"0.2.0"))
    response = await review(site, "0.2.0")
    assert response.status_code == 503
    assert response.json() == {"detail": "installed_manifest_unavailable"}


async def test_older_selection_remains_ineligible_and_direction_is_serialized(site, monkeypatch):
    await install(site)
    publish(site, "0.0.8", MANIFEST.replace(b"0.1.0", b"0.0.8"))
    rejected = await review(site, "0.0.8")
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "invalid_management_request"}

    catalog = site.host.preflight.catalog
    select = catalog.select

    async def allow_older_review(*args, **options):
        return await select(*args, **(options | {"current_version": None}))

    # Supply an otherwise verified older candidate only to exercise the response contract.
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "select", allow_older_review)
        response = await review(site, "0.0.8")
    assert response.status_code == 200, response.text
    changes = response.json()["changes"]
    assert (changes["from_version"], changes["to_version"], changes["direction"]) == (
        "0.1.0",
        "0.0.8",
        "downgrade",
    )
    refused = await site.client.post(
        OWNER + "/update",
        json={"handle": response.json()["handle"], "idempotency_key": "older-review-only"},
    )
    assert refused.status_code == 400


async def test_republished_release_bytes_are_refused_by_name(site):
    """The acceptance reproduction: same version, other bytes, higher generation."""
    first = await review(site, "0.1.0")
    assert first.status_code == 200, first.text
    publish(site, "0.2.0", MANIFEST.replace(b"0.1.0", b"0.2.0"))
    assert (await site.client.post("/api/plugins/catalog/refresh")).status_code == 200
    changed = site.doc["plugins"][0]["releases"]
    changed[-1] = {**changed[-1], "sha256": "c" * 64}
    site.doc["generation"] += 1
    site.index.write_bytes(encoded(site.doc))
    refused = await site.client.post("/api/plugins/catalog/refresh")
    assert refused.status_code == 409
    assert refused.json() == {"detail": "changed_release_history"}
