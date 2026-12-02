"""Run the trusted owner bootstrap twice and use its isolated, durable helper identity."""

from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from support.plugin_migration_bundle import CREATE, SCHEMA, TABLE, package, revision
from test_pg_plugin_ddl_role import run
from test_plugin_models import seed

from scripts import provision_plugin_role
from scripts.provision_app_role import provision

pytestmark = pytest.mark.integration


def test_bootstrap_reuses_private_login_and_preserves_least_privilege(
    database_url, migrated, tmp_path
):
    url = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    suffix = uuid4().hex[:12]
    runtime, helper = f"app_{suffix}", f"ddl_{suffix}"
    password = uuid4().hex
    private = tmp_path / "helper"
    private.mkdir(mode=0o700)
    credential = private / "connection"
    with psycopg.connect(url, autocommit=True) as owner:
        try:
            for _ in range(2):
                with psycopg.connect(url) as bootstrap:
                    provision(bootstrap, runtime, password)
                    provision_plugin_role.bootstrap(
                        bootstrap, url, runtime, credential, helper=helper
                    )
                provision_plugin_role.verify(credential, runtime)
            assert credential.stat().st_mode & 0o777 == 0o600
            assert owner.execute(
                """SELECT has_table_privilege(%s,'plugin_applied_revisions','SELECT')
                   AND NOT has_table_privilege(%s,'plugin_applied_revisions',
                                               'UPDATE,DELETE,INSERT')
                   AND has_column_privilege(%s,'plugin_restart_sessions','revoked_at','UPDATE')
                   AND NOT has_column_privilege(%s,'plugin_restart_sessions',
                                                'boot_generation','UPDATE')""",
                (runtime,) * 4,
            ).fetchone() == (True,)
            admin = create_engine(make_url(url).set(drivername="postgresql+psycopg"))
            worker = provision_plugin_role.helper_engine(credential)
            try:
                with admin.begin() as connection:
                    seed(connection, operation=True)
                bundle = package(tmp_path, {"one": revision("p1", ddl=CREATE)}, "p1")
                assert [item["revision"] for item in run(worker, runtime, tmp_path, bundle)] == [
                    "p1"
                ]
                app_url = make_url(url).set(username=runtime, password=password)
                with psycopg.connect(app_url.render_as_string(hide_password=False)) as app:
                    app.execute(
                        sql.SQL("INSERT INTO {} (id) VALUES (17)").format(
                            sql.Identifier(SCHEMA, TABLE)
                        )
                    )
                    assert app.execute(
                        sql.SQL("SELECT id FROM {}").format(sql.Identifier(SCHEMA, TABLE))
                    ).fetchone() == (17,)
            finally:
                worker.dispose()
                admin.dispose()
            owner.execute("GRANT CREATE ON SCHEMA healthos_plugins TO PUBLIC")
            with pytest.raises(ValueError, match="unexpected projection schema grant"):
                with psycopg.connect(url) as bootstrap:
                    provision_plugin_role.bootstrap(
                        bootstrap, url, runtime, credential, helper=helper
                    )
            owner.execute("REVOKE CREATE ON SCHEMA healthos_plugins FROM PUBLIC")
            owner.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA healthos_plugins "
                    "GRANT SELECT ON TABLES TO PUBLIC"
                ).format(sql.Identifier(helper))
            )
            with pytest.raises(ValueError, match="unsafe projection default"):
                with psycopg.connect(url) as bootstrap:
                    provision_plugin_role.bootstrap(
                        bootstrap, url, runtime, credential, helper=helper
                    )
        finally:
            for name in (helper, runtime):
                if owner.execute("SELECT to_regrole(%s)", (name,)).fetchone()[0]:
                    owner.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
                    owner.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
