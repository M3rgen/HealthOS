"""Projection restore must reject an unsafe target before opening the dump or cleaning objects."""

import json

import pytest

from scripts import plugin_volume_backup as backup


@pytest.mark.parametrize("target", ["postgres", "template0", "template1"])
def test_system_databases_are_never_cleaned(target, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "output", lambda *_: pytest.fail("invoked Docker for a system DB"))
    with pytest.raises(ValueError, match="HealthOS archive"):
        backup.restore_projection(tmp_path / "unused.dump.age", target)


@pytest.mark.parametrize(
    ("role", "container_state", "role_check", "expected"),
    [
        ("postgres", "", "t", "dedicated application login"),
        ("health", "", "t", "dedicated application login"),
        ("pg_read_all_data", "", "t", "dedicated application login"),
        ("healthos_plugin_ddl", "", "t", "dedicated application login"),
        ("healthos_app", "restarting", "t", "stop app"),
        ("healthos_app", "", "f", "preflight failed"),
    ],
)
def test_role_and_quiescence_precede_live_restore(
    role, container_state, role_check, expected, tmp_path, monkeypatch
):
    def output(*argv):
        if "config" in argv:
            return json.dumps(
                {
                    "services": {
                        "provision-app-role": {"environment": {"POSTGRES_APP_USER": role}},
                        "postgres": {"environment": {"POSTGRES_DB": "health"}},
                    },
                    "volumes": {part: {"name": part} for part in backup.VOLUMES},
                }
            )
        if "psql" in argv:
            return role_check
        if "inspect" in argv:
            return container_state
        if "ps" in argv:
            return "container" if container_state else ""
        pytest.fail("unexpected Docker operation")

    monkeypatch.setattr(backup, "output", output)
    with pytest.raises(ValueError, match=expected):
        backup.restore_projection(tmp_path / "unused.dump.age", "health")
