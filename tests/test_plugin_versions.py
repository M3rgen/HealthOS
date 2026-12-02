"""SemVer ordering must not silently become host-version ordering."""

import pytest

from app.core.plugin_versions import PluginVersion, healthos_version, is_compatible


@pytest.mark.parametrize("value", ["1", "1.0", "01.0.0", "1.0.0-01", "1.0.0+", "1.2.3.4", "v1.0.0"])
def test_invalid_semver(value):
    with pytest.raises(ValueError):
        PluginVersion.parse(value)


def test_semver_spec_precedence_and_build_aliases():
    ordered = [
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
        "1.0.1",
        "1.10.0",
        "2.0.0",
    ]
    parsed = [PluginVersion.parse(value) for value in ordered]
    assert sorted(reversed(parsed)) == parsed
    assert len(set(parsed)) == len(parsed)
    assert PluginVersion.parse("1.0.0+one") == PluginVersion.parse("1.0.0+two")
    assert len({PluginVersion.parse("1.0.0"), PluginVersion.parse("1.0.0+build")}) == 1


def test_numeric_host_versions_and_exclusive_boundaries():
    assert healthos_version("0.2.5") == healthos_version("0.2.5.0")
    assert healthos_version("0.2.5") < healthos_version("0.2.5.1") < healthos_version("0.2.6")
    bounds = {"plugin_api": 1, "healthos_min": "0.2.5.1", "healthos_max_exclusive": "0.3.0"}
    assert is_compatible(bounds, "0.2.5.1")
    assert not is_compatible(bounds, "0.2.5")
    assert not is_compatible(bounds, "0.3.0")
    assert not is_compatible(bounds, "0.2.6", supported_apis=(2,))
    with pytest.raises(ValueError):
        is_compatible({**bounds, "healthos_min": "0.3.0"}, "0.2.6")


@pytest.mark.parametrize("value", ["1.2", "1.2.3.4.5", "1.2.3-alpha", "01.2.3", "1.2.3\n"])
def test_invalid_host_versions(value):
    with pytest.raises(ValueError):
        healthos_version(value)
