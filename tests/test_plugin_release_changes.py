"""Declaration comparison is independent of installation and configuration state."""

from copy import deepcopy
from tomllib import loads

import pytest

from app.core.plugin_release_changes import release_changes
from tests.test_plugin_archives import MANIFEST


@pytest.fixture
def baseline():
    manifest = loads(MANIFEST.decode())
    return manifest, {
        "owner_id": 71,
        "repository_id": 92,
        "repository": manifest["repository"],
    }


def receiver(handler, rate=7):
    return {
        "handler": handler,
        "method": "POST",
        "path": "/webhooks/" + handler,
        "secret": handler + "_key",
        "max_body_bytes": 1024,
        "requests_per_minute": rate,
    }


def declarations(manifest):
    old = deepcopy(manifest)
    new = deepcopy(manifest)
    old["permissions"]["outbound_hosts"] = ["stay.example", "retired.example"]
    new["permissions"] = {
        "health_data": "write",
        "secrets": True,
        "outbound_hosts": ["zinc.example", "amber.example", "stay.example"],
        "purposes": {"tr": "Örnek dışa aktarım", "en": "Sample export"},
    }
    old.update(
        extensions=["webhooks", "routes"],
        requires_packages=["PyYAML", "alembic"],
        public_receivers=[receiver("swap"), receiver("retired")],
        settings_schema={
            "properties": dict.fromkeys(("retired", "stable", "up", "down"), {}),
            "required": ["retired", "down"],
        },
        migrations={"head": "sample_first"},
    )
    new.update(
        version="0.2.0",
        extensions=["webhooks", "exporters"],
        requires_packages=["httpx", "Alembic"],
        public_receivers=[receiver("zinc"), receiver("swap", rate=9), receiver("amber")],
        settings_schema={
            "properties": dict.fromkeys(("up", "added", "stable", "down"), {"default": "sample"}),
            "required": ["up", "added"],
        },
        migrations={"head": "sample_second"},
        compatibility={**old["compatibility"], "healthos_max_exclusive": "0.5.0"},
    )
    return old, new


def test_compares_every_declaration_with_sorted_additions_and_removals(baseline):
    manifest, publisher = baseline
    old, new = declarations(manifest)
    replacement = {
        "owner_id": 84,
        "repository_id": 105,
        "repository": "https://github.com/example/sample",
    }
    new["repository"] = replacement["repository"]
    changes = release_changes(old, new, publisher, replacement)

    assert (changes["from_version"], changes["to_version"], changes["direction"]) == (
        "0.1.0",
        "0.2.0",
        "upgrade",
    )
    assert changes["health_data"] == {"before": "read", "after": "write", "changed": True}
    assert changes["secrets"] == {"before": False, "after": True, "changed": True}
    assert changes["outbound_hosts"] == {
        "added": ["amber.example", "zinc.example"],
        "removed": ["retired.example"],
    }
    assert changes["purposes"] == {
        "before": old["permissions"]["purposes"],
        "after": new["permissions"]["purposes"],
        "changed": True,
    }
    assert changes["extensions"] == {"added": ["exporters"], "removed": ["routes"]}
    assert changes["requires_packages"] == {"added": ["httpx"], "removed": ["pyyaml"]}
    assert changes["receivers"] == {
        "added": [receiver("amber"), receiver("swap", rate=9), receiver("zinc")],
        "removed": [receiver("retired"), receiver("swap")],
    }
    assert changes["settings"] == {
        "added": ["added"],
        "removed": ["retired"],
        "required_changed": {
            "down": {"before": True, "after": False, "changed": True},
            "up": {"before": False, "after": True, "changed": True},
        },
    }
    assert list(changes["settings"]["required_changed"]) == ["down", "up"]
    assert changes["migration_head"] == {
        "before": "sample_first",
        "after": "sample_second",
        "changed": True,
    }
    assert changes["adds_migrations"] is True
    assert changes["compatibility"] == {
        "before": old["compatibility"],
        "after": new["compatibility"],
        "changed": True,
    }
    assert changes["publisher_changed"] is True
    assert changes["publisher"] == {"before": publisher, "after": replacement, "changed": True}

    for manifest in (old, new):
        for key in ("extensions", "requires_packages", "public_receivers"):
            manifest[key].reverse()
        manifest["permissions"]["outbound_hosts"].reverse()
        manifest["settings_schema"]["required"].reverse()
    assert release_changes(old, new, publisher, replacement) == changes


@pytest.mark.parametrize("populated", [False, True])
def test_unchanged_declarations_and_empty_optional_lists(baseline, populated):
    old, publisher = baseline
    if populated:
        _, old = declarations(old)
    new = deepcopy(old)
    changes = release_changes(old, new, publisher, deepcopy(publisher))
    for field in ("health_data", "secrets", "migration_head"):
        assert changes[field]["changed"] is False
        assert changes[field]["before"] == changes[field]["after"]
    for field in ("outbound_hosts", "extensions", "requires_packages", "receivers"):
        assert changes[field] == {"added": [], "removed": []}
    assert changes["settings"] == {"added": [], "removed": [], "required_changed": {}}
    assert changes["purposes"] is changes["compatibility"] is changes["publisher"] is None
    assert changes["publisher_changed"] is changes["adds_migrations"] is False


def test_downgrade_uses_semver_and_does_not_call_an_older_head_new(baseline):
    old, publisher = baseline
    old["version"] = "0.10.0"
    old["migrations"] = {"head": "sample_second"}
    new = {**old, "version": "0.9.0", "migrations": {"head": "sample_first"}}
    changes = release_changes(old, new, publisher, publisher)
    assert changes["direction"] == "downgrade"
    assert changes["migration_head"] == {
        "before": "sample_second",
        "after": "sample_first",
        "changed": True,
    }
    assert changes["adds_migrations"] is False


def test_removing_a_migration_head_is_not_an_addition(baseline):
    old, publisher = baseline
    new = {**old, "version": "0.2.0"}
    old["migrations"] = {"head": "sample_first"}
    changes = release_changes(old, new, publisher, publisher)
    assert changes["migration_head"] == {"before": "sample_first", "after": None, "changed": True}
    assert changes["adds_migrations"] is False
