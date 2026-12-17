"""Input rules of scripts/provision_app_role.py; the database part is in tests/integration."""

from __future__ import annotations

import secrets
from unittest.mock import MagicMock

import pytest
from psycopg import sql

from scripts import provision_app_role as provisioner

MANAGED_REQUIRED = "managed deployments require a separate application role and password"


@pytest.fixture(autouse=True)
def no_connection(monkeypatch):
    def forbidden(*args, **kwargs):  # pragma: no cover
        raise AssertionError("must not connect")

    monkeypatch.setattr(provisioner.psycopg, "connect", forbidden)


def test_explicit_owner_runtime_opt_out_is_left_alone(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://health:long-owner-password@db/health")
    monkeypatch.delenv("POSTGRES_APP_USER", raising=False)
    monkeypatch.delenv("POSTGRES_APP_PASSWORD", raising=False)
    monkeypatch.setenv("POSTGRES_ALLOW_OWNER_RUNTIME", "1")
    assert provisioner.main() == 0
    assert "nothing to do" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("user", "password", "message"),
    [
        ("healthos_app", "", "together"),
        ("", "a" * 32, "together"),
        ("Bad-Name", "a" * 32, "identifier"),
        ("health", "a" * 32, "owner"),
        ("postgres", "a" * 32, "owner"),
        ("healthos_app", "short", "URL-safe"),
        ("healthos_app", "a" * 31 + " ", "URL-safe"),
        ("healthos_app", "p@ss/word" * 4, "URL-safe"),
    ],
)
def test_bad_configuration_is_refused_before_connecting(
    monkeypatch, capsys, user, password, message
):
    monkeypatch.setenv("DATABASE_URL", "postgresql://health:long-owner-password@db/health")
    monkeypatch.setenv("POSTGRES_APP_USER", user)
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", password)
    assert provisioner.main() == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("user", "password", "message"),
    [
        ("", "", MANAGED_REQUIRED),
        ("", "fixture", MANAGED_REQUIRED),
        ("fixture_runtime_role", "", MANAGED_REQUIRED),
        ("healthos_plugin_ddl", "fixture", MANAGED_REQUIRED),
        ("Invalid-Fixture", "fixture", "must be a plain lower-case identifier"),
        ("fixture_runtime_role", "fixture", "must be 24-512 URL-safe characters"),
        ("fixture_owner", "fixture", "must not name a privileged or owner role"),
        ("fixture_runtime_role", "fixture" * 5, "is weaker than a generated secret"),
    ],
)
def test_managed_check_only_reports_same_error_as_provisioning(
    monkeypatch, capsys, tmp_path, user, password, message
):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture_owner@db/fixture_database")
    monkeypatch.setenv("POSTGRES_APP_USER", user)
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", password)
    monkeypatch.setenv("POSTGRES_ALLOW_OWNER_RUNTIME", "1")
    monkeypatch.delenv("HEALTHOS_ALLOW_LEGACY_SECRETS", raising=False)
    credential = tmp_path / "helper-credential"
    assert provisioner.main(credential) == 2
    provisioned = capsys.readouterr()
    assert provisioner.main(check_only=True) == 2
    checked = capsys.readouterr()
    assert checked == provisioned
    assert not checked.out and message in checked.err
    assert not credential.exists()


def test_managed_check_only_accepts_valid_settings_without_connecting(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture_owner@db/fixture_database")
    monkeypatch.setenv("POSTGRES_APP_USER", "fixture_runtime_role")
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", secrets.token_hex(32))
    assert provisioner.main(check_only=True) == 0
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def presence_only_connection():
    def connect(tables):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        probes = []

        def execute(query, params=None):
            if query == "SELECT to_regclass(%s)":
                (qualified_name,) = params
                assert qualified_name.startswith("public.")
                table = qualified_name.removeprefix("public.")
                probes.append(("table", table))
                row = (table if table in tables else None,)
            elif query == "SELECT to_regclass('public.webhook_status_events')":
                probes.append(("table", "webhook_status_events"))
                row = (None,)
            else:
                table = probes[-1][1]
                assert table in tables and params is None
                assert query == sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(
                    sql.Identifier(table)
                )
                probes.append(("row", table))
                row = (tables[table],)
            cursor.fetchone.return_value = row

        cursor.execute.side_effect = execute
        return conn, probes

    return connect


@pytest.mark.parametrize(
    "table",
    [
        "apple_payloads",
        "apple_raw_records",
        "apple_imports",
        "apple_sources",
        "apple_import_packages",
        "apple_import_package_members",
        "plugin_payloads",
        "plugin_payload_chunks",
        "plugin_import_operations",
        "plugin_records",
        "plugin_observations",
        "plugin_legacy_archives",
        "plugin_metric_results",
    ],
)
def test_holds_archive_one_apple_or_plugin_table(presence_only_connection, table):
    conn, probes = presence_only_connection({table: True})

    assert provisioner.holds_archive(conn) is True
    before_match = provisioner.ARCHIVE_TABLES[: provisioner.ARCHIVE_TABLES.index(table)]
    assert probes == [("table", name) for name in before_match] + [
        ("table", table),
        ("row", table),
    ]


def test_missing_tables_and_empty_seed_are_new(presence_only_connection):
    tables = {"raw_health_data": False, "plugin_payloads": False}
    conn, probes = presence_only_connection(tables)

    assert provisioner.holds_archive(conn) is False
    assert ("row", "raw_health_data") in probes
    assert ("row", "plugin_payloads") in probes
    assert ("table", "apple_payloads") in probes
    assert ("row", "apple_payloads") not in probes


@pytest.mark.parametrize("table", ["installed_plugins", "plugin_settings"])
def test_only_plugin_configuration_does_not_bypass_new_install_check(
    presence_only_connection, monkeypatch, capsys, table
):
    conn, probes = presence_only_connection({table: True})
    conn.__enter__.return_value = conn
    monkeypatch.setattr(provisioner.psycopg, "connect", lambda *_args, **_kwargs: conn)
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture_owner@db/fixture_database")
    for name in ("POSTGRES_APP_USER", "POSTGRES_APP_PASSWORD", "POSTGRES_ALLOW_OWNER_RUNTIME"):
        monkeypatch.delenv(name, raising=False)

    assert provisioner.main() == 2
    assert "new install" in capsys.readouterr().err
    assert ("table", table) not in probes
