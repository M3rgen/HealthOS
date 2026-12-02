"""Run the production migration boundary as a distinct PostgreSQL login."""

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.plugin_migration_bundle import (
    ADD,
    CREATE,
    INDEX,
    PREFIX,
    SCHEMA,
    TABLE,
    VERSION,
    package,
    revision,
)
from test_plugin_models import OPERATION_ID, OWNER, operation_values, put, seed

from scripts.plugin_migration_catalog import INTENT_COLUMNS
from scripts.plugin_migration_runner import MigrationRefused, run_migrations

pytestmark = pytest.mark.integration


@pytest.fixture
def roles(database_url, migrated):
    url = make_url(database_url).set(drivername="postgresql+psycopg")
    admin = create_engine(url)
    suffix, password = uuid4().hex[:12], uuid4().hex
    runtime, ddl = "p06_app_" + suffix, "p06_ddl_" + suffix
    helper = create_engine(url.set(username=ddl, password=password))
    app = create_engine(url.set(username=runtime, password=password))
    try:
        with admin.begin() as conn:
            for role in (runtime, ddl):
                conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN NOINHERIT PASSWORD '{password}'")
            conn.exec_driver_sql("CREATE SCHEMA healthos_plugins")
            conn.exec_driver_sql(f"GRANT USAGE,CREATE ON SCHEMA healthos_plugins TO {ddl}")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA healthos_plugins TO {runtime}")
            conn.exec_driver_sql(f"GRANT SELECT,INSERT ON public.plugin_applied_revisions TO {ddl}")
            conn.exec_driver_sql(f"GRANT SELECT ON public.plugin_applied_revisions TO {runtime}")
            for table, fields in INTENT_COLUMNS.items():
                names = ",".join(f'"{k}"' for k in sorted(fields))
                conn.exec_driver_sql(f"GRANT SELECT ({names}) ON public.{table} TO {ddl}")
            seed(conn, operation=True)
        yield admin, helper, app, runtime, ddl
    finally:
        helper.dispose()
        app.dispose()
        with admin.begin() as conn:
            for role in (runtime, ddl):
                if conn.scalar(text("SELECT oid FROM pg_roles WHERE rolname=:r"), {"r": role}):
                    conn.exec_driver_sql(f"DROP OWNED BY {role} CASCADE")
                    conn.exec_driver_sql(f"DROP ROLE {role}")
        admin.dispose()


def run(helper, runtime, root: Path, bundle, safe_path=True, operation_id=OPERATION_ID):
    request = SimpleNamespace(
        plugin_id=bundle[1]["id"],
        operation_id=operation_id,
        target_revision=bundle[1].get("migrations", {}).get("head"),
    )
    with helper.begin() as conn:
        if safe_path:
            conn.exec_driver_sql("SET LOCAL search_path TO pg_catalog, pg_temp")
        return run_migrations(conn, root, request, *bundle, runtime)


def test_real_roles_additive_upgrade_recovery_and_old_reader(roles, tmp_path):
    admin, helper, app, runtime, ddl = roles
    initial = {"one": revision("p1", ddl=CREATE)}
    bundle = package(tmp_path, initial, "p1")
    assert [r["revision"] for r in run(helper, runtime, tmp_path, bundle)] == ["p1"]
    with app.begin() as c:
        c.exec_driver_sql(f"INSERT INTO {SCHEMA}.{TABLE}(id) VALUES (5)")
    final = package(
        tmp_path,
        initial | {"two": revision("p2", "p1", ADD), "three": revision("p3", "p2", INDEX)},
        "p3",
    )
    graph = run(helper, runtime, tmp_path, final)
    assert [r["revision"] for r in graph] == ["p1", "p2", "p3"]
    assert run(helper, runtime, tmp_path, final) == graph
    with app.begin() as c:
        assert c.exec_driver_sql(f"SELECT id FROM {SCHEMA}.{TABLE}").scalars().all() == [5]
        c.exec_driver_sql(f"INSERT INTO {SCHEMA}.{TABLE}(id) VALUES (6)")
        assert c.exec_driver_sql(f"SELECT version_num FROM {SCHEMA}.{VERSION}").scalars().all() == [
            "p3"
        ]
        assert not c.scalar(
            text("SELECT has_table_privilege(current_user,:v,'UPDATE,DELETE,TRUNCATE,INSERT')"),
            {"v": f"{SCHEMA}.{VERSION}"},
        )
    with admin.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM public.plugin_applied_revisions")) == 3
    changed = package(
        tmp_path,
        initial
        | {
            "one": revision("p1", ddl=CREATE) + "\n",
            "two": revision("p2", "p1", ADD),
            "three": revision("p3", "p2", INDEX),
        },
        "p3",
    )
    with pytest.raises(MigrationRefused, match="migration_history"):
        run(helper, runtime, tmp_path, changed)


def test_refusals_and_transactional_rollback(roles, tmp_path):
    admin, helper, _, runtime, ddl = roles
    initial = {"one": revision("p1", ddl=CREATE)}
    bundle = package(tmp_path, initial, "p1")
    with pytest.raises(MigrationRefused, match="migration_search_path"):
        run(helper, runtime, tmp_path, bundle, False)
    with pytest.raises(MigrationRefused, match="migration_role"):
        run(admin, runtime, tmp_path, bundle)
    with pytest.raises(MigrationRefused, match="migration_role"):
        run(helper, ddl, tmp_path, bundle)
    with admin.begin() as c:
        c.exec_driver_sql(f"GRANT UPDATE ON public.plugin_applied_revisions TO {ddl}")
    with pytest.raises(MigrationRefused, match="migration_core_acl"):
        run(helper, runtime, tmp_path, bundle)
    with admin.begin() as c:
        c.exec_driver_sql(f"REVOKE UPDATE ON public.plugin_applied_revisions FROM {ddl}")
        c.exec_driver_sql(
            "ALTER TABLE public.raw_health_data DISABLE TRIGGER raw_health_data_no_delete"
        )
    with pytest.raises(MigrationRefused, match="migration_guards"):
        run(helper, runtime, tmp_path, bundle)
    with admin.begin() as c:
        c.exec_driver_sql(
            "ALTER TABLE public.raw_health_data ENABLE ALWAYS TRIGGER raw_health_data_no_delete"
        )
    duplicate = package(tmp_path, initial | {"two": revision("p2", "p1", CREATE)}, "p2")
    with pytest.raises(MigrationRefused, match="migration_failed"):
        run(helper, runtime, tmp_path, duplicate)
    with admin.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM public.plugin_applied_revisions")) == 0
        assert c.scalar(text("SELECT to_regclass(:t)"), {"t": f"{SCHEMA}.{TABLE}"}) is None
        assert c.scalar(text("SELECT to_regclass(:t)"), {"t": f"{SCHEMA}.{VERSION}"}) is None


def test_contended_projection_does_not_advance_history(roles, tmp_path):
    admin, helper, _, runtime, _ = roles
    initial = {"one": revision("p1", ddl=CREATE)}
    run(helper, runtime, tmp_path, package(tmp_path, initial, "p1"))
    final = package(tmp_path, initial | {"two": revision("p2", "p1", ADD)}, "p2")
    with admin.begin() as c:
        c.exec_driver_sql(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS SHARE MODE")
        with pytest.raises(MigrationRefused, match="migration_failed"):
            run(helper, runtime, tmp_path, final)
        assert c.exec_driver_sql(f"SELECT version_num FROM {SCHEMA}.{VERSION}").scalar_one() == "p1"
    assert len(run(helper, runtime, tmp_path, final)) == 2


def test_borrowed_database_privilege_and_callable_definer_refused(roles, tmp_path):
    admin, helper, _, runtime, ddl = roles
    candidate = package(tmp_path, {"one": revision("p1", ddl=CREATE)}, "p1")
    with admin.begin() as c:
        c.exec_driver_sql(f"GRANT {ddl} TO {runtime}")
    with pytest.raises(MigrationRefused, match="migration_role"):
        run(helper, runtime, tmp_path, candidate)
    with admin.begin() as c:
        c.exec_driver_sql(f"REVOKE {ddl} FROM {runtime}")
        c.exec_driver_sql(
            "CREATE FUNCTION public.fixture_scalar() RETURNS int "
            "LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'"
        )
    with pytest.raises(MigrationRefused, match="migration_role"):
        run(helper, runtime, tmp_path, candidate)
    with admin.begin() as c:
        c.exec_driver_sql("REVOKE ALL ON FUNCTION public.fixture_scalar() FROM PUBLIC")
    assert len(run(helper, runtime, tmp_path, candidate)) == 1


def test_version_pointer_or_missing_release_history_requires_recovery(roles, tmp_path):
    admin, helper, _, runtime, _ = roles
    candidate = package(tmp_path, {"one": revision("p1", ddl=CREATE)}, "p1")
    assert len(run(helper, runtime, tmp_path, candidate)) == 1
    with pytest.raises(MigrationRefused, match="migration_history"):
        run(helper, runtime, tmp_path, ({"migrations": []}, {"id": OWNER}))
    with admin.begin() as c:
        c.exec_driver_sql(f"UPDATE {SCHEMA}.{VERSION} SET version_num='unrecorded'")
    with pytest.raises(MigrationRefused, match="migration_history"):
        run(helper, runtime, tmp_path, candidate)
    with admin.connect() as c:
        assert c.exec_driver_sql(
            "SELECT revision FROM public.plugin_applied_revisions"
        ).scalars().all() == ["p1"]


def test_two_plugins_with_overlapping_prefixes_keep_distinct_ownership(roles, tmp_path):
    from app.core.plugin_paths import sql_prefix

    admin, helper, _, runtime, _ = roles
    sibling = OWNER + "-next"
    sibling_operation = str(uuid4())
    sibling_root = tmp_path / "sibling"
    sibling_root.mkdir()
    sibling_table = sql_prefix(sibling) + "daily_steps"
    assert sibling_table.startswith(sql_prefix(OWNER))
    with admin.begin() as c:
        put(c, "installed_plugins", id=sibling, state="disabled", registry_identity="off")
        put(
            c, "plugin_operations", **(operation_values(sibling_operation) | {"plugin_id": sibling})
        )
    extended = package(
        sibling_root, {"one": revision("s1", ddl=CREATE.replace(TABLE, sibling_table))}, "s1"
    )
    extended[1]["id"] = sibling
    assert len(run(helper, runtime, sibling_root, extended, operation_id=sibling_operation)) == 1
    initial = {"one": revision("p1", ddl=CREATE)}
    own = package(tmp_path, initial, "p1")
    assert len(run(helper, runtime, tmp_path, own)) == 1
    foreign_target = package(
        tmp_path, initial | {"two": revision("p2", "p1", ADD.replace(TABLE, sibling_table))}, "p2"
    )
    with pytest.raises(MigrationRefused, match="migration_object_owner"):
        run(helper, runtime, tmp_path, foreign_target)
    updated = package(tmp_path, initial | {"two": revision("p2", "p1", ADD)}, "p2")
    assert len(run(helper, runtime, tmp_path, updated)) == 2
    assert len(run(helper, runtime, sibling_root, extended, operation_id=sibling_operation)) == 1
    with admin.connect() as c:
        assert (
            c.scalar(
                text("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema=:s AND table_name=:t AND column_name='note'"""),
                {"s": SCHEMA, "t": sibling_table},
            )
            == 0
        )


def test_runtime_cannot_maintain_its_projection_version_table(roles, tmp_path):
    admin, helper, _, runtime, _ = roles
    candidate = package(tmp_path, {"one": revision("p1", ddl=CREATE)}, "p1")
    assert len(run(helper, runtime, tmp_path, candidate)) == 1
    with admin.begin() as c:
        if c.dialect.server_version_info >= (17,):
            c.exec_driver_sql(f"GRANT MAINTAIN ON {SCHEMA}.{VERSION} TO {runtime}")
        else:
            c.exec_driver_sql(f"GRANT UPDATE (version_num) ON {SCHEMA}.{VERSION} TO {runtime}")
    with pytest.raises(MigrationRefused, match="migration_projection_acl"):
        run(helper, runtime, tmp_path, candidate)


def test_restore_with_missing_declared_column_or_index_keeps_prior_evidence(roles, tmp_path):
    admin, helper, app, runtime, _ = roles
    candidate = package(
        tmp_path,
        {
            "one": revision("p1", ddl=CREATE),
            "two": revision("p2", "p1", ADD),
            "three": revision("p3", "p2", INDEX),
        },
        "p3",
    )
    assert len(run(helper, runtime, tmp_path, candidate)) == 3
    name = f"{SCHEMA}.{TABLE}"
    index = PREFIX + "note_idx"
    with app.begin() as c:
        c.exec_driver_sql(f"INSERT INTO {name} (id, note) VALUES (1, 'preserved')")
    # Restore discrepancies are modeled by reversible renames/type changes: the fixture's
    # application row and both sources of revision evidence survive every refused recovery.
    discrepancies = [
        (
            f"ALTER INDEX {SCHEMA}.{index} RENAME TO recovered_idx",
            f"ALTER INDEX {SCHEMA}.recovered_idx RENAME TO {index}",
        ),
        (
            f"ALTER TABLE {name} RENAME COLUMN note TO recovered_note",
            f"ALTER TABLE {name} RENAME COLUMN recovered_note TO note",
        ),
        (
            f"ALTER TABLE {name} ALTER COLUMN note TYPE varchar(80)",
            f"ALTER TABLE {name} ALTER COLUMN note TYPE text",
        ),
    ]
    for incomplete, repair in discrepancies:
        with admin.begin() as c:
            c.exec_driver_sql(incomplete)
        with pytest.raises(MigrationRefused, match="migration_history"):
            run(helper, runtime, tmp_path, candidate)
        with admin.begin() as c:
            assert (
                c.exec_driver_sql(
                    "SELECT count(*) FROM public.plugin_applied_revisions"
                ).scalar_one()
                == 3
            )
            assert (
                c.exec_driver_sql(f"SELECT version_num FROM {SCHEMA}.{VERSION}").scalar_one()
                == "p3"
            )
            c.exec_driver_sql(repair)
    assert len(run(helper, runtime, tmp_path, candidate)) == 3
    with app.connect() as c:
        assert c.exec_driver_sql(f"SELECT id,note FROM {name}").all() == [(1, "preserved")]
