"""Live PostgreSQL plugin integrity, competing writes and privilege assumptions."""

import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Barrier, Event

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from support.apple_migration import LEGACY_PLACEHOLDER, LEGACY_STAMPS, set_stamp
from support.migration_chain import (
    APPLE_TABLES,
    HEAD,
    RECEIVER_GRANTS,
    daily_validity_core_triggers,
    raw_seen_foreign_key_triggers,
    selected_replaced_core_triggers,
    step_packet_triggers,
)
from test_plugin_migration import (
    CORE_HEAD,
    check_core_guards,
    check_receiver_grant_digest_migration,
    core_evidence,
    plugin_schema_diff,
    seed_core_evidence,
)
from test_plugin_models import (
    CHUNKS,
    IMMUTABLE,
    LEGACY_LINKS,
    NATIVE_LINKS,
    NOW,
    OPERATION_ID,
    OTHER,
    OWNER,
    PAYLOADS,
    STREAM_PAIRS,
    TABLES,
    check_durable_state,
    check_final_receipt,
    check_import_uniqueness,
    check_legacy_links,
    check_mapping_storage,
    check_native_links,
    check_operation_owner,
    check_payload_deduplication,
    check_release_storage_boundary,
    check_stream_ownership,
    evidence,
    operation_values,
    put,
    seed,
    stream_values,
)

from app.db.base import Base
from migrations.versions import plugin_v1_tables as revision

pytestmark = pytest.mark.integration


@pytest.fixture
def engine(database_url):
    instance = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    try:
        yield instance
    finally:
        instance.dispose()


@pytest.fixture(params=["model", "migration"])
def schema(request, engine, alembic_config):
    if request.param == "model":
        Base.metadata.create_all(engine)
    else:
        command.upgrade(alembic_config, "head")
    return engine


@pytest.mark.parametrize("table,role,parent", NATIVE_LINKS)
def test_native_evidence_uses_same_owner(schema, table, role, parent):
    with schema.begin() as connection:
        check_native_links(connection, table, role, parent)


@pytest.mark.parametrize("table,role,parent", LEGACY_LINKS)
def test_all_typed_legacy_links(schema, table, role, parent):
    with schema.begin() as connection:
        check_legacy_links(connection, table, role, parent)
        catalog = inspect(connection)
        foreign_keys = {key["name"]: key for key in catalog.get_foreign_keys(table)}
        expected = f"fk_{table}_legacy_{role}"
        assert foreign_keys[expected]["constrained_columns"] == [
            "plugin_id",
            f"legacy_{role}_type",
            f"legacy_{role}_id",
        ]
        assert foreign_keys[expected]["referred_columns"] == ["plugin_id", "evidence_type", "id"]
        assert foreign_keys[expected]["referred_table"] == "plugin_legacy_archives"
        unique = {
            key["name"]: key for key in catalog.get_unique_constraints("plugin_legacy_archives")
        }
        assert unique["uq_plugin_legacy_archives_typed_owner"]["column_names"] == [
            "plugin_id",
            "evidence_type",
            "id",
        ]


@pytest.mark.parametrize("table", ["plugin_audit", "plugin_applied_revisions"])
def test_operation_references_are_plugin_scoped(schema, table):
    with schema.begin() as connection:
        check_operation_owner(connection, table)


def test_durable_state_and_mapping_controls(engine, migrated):
    with engine.begin() as connection:
        check_durable_state(connection)
        assert (
            connection.exec_driver_sql(
                "SELECT bool_or(enabled) FROM installed_plugins"
            ).scalar_one()
            is False
        )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO installed_plugins (id,state,registry_identity) "
            "VALUES ('raw','staged','off')"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT enabled FROM installed_plugins WHERE id='raw'"
            ).scalar_one()
            is False
        )


def test_mapping_retains_full_source_key_and_validates_type(engine, migrated):
    with engine.begin() as connection:
        check_mapping_storage(connection)


@pytest.mark.parametrize("status", ["pending", "running"])
@pytest.mark.parametrize("key", [{}, {"admission_key": None}, {"admission_key": "active"}])
def test_import_admission_is_unique_with_or_without_key(engine, migrated, status, key):
    with engine.begin() as connection:
        check_import_uniqueness(connection, status, key)


@pytest.mark.parametrize("complete", [False, True])
def test_only_complete_nonstream_payloads_deduplicate(engine, migrated, complete):
    with engine.begin() as connection:
        check_payload_deduplication(connection, complete)


@pytest.mark.parametrize(
    "table,field,limit",
    [
        ("installed_plugins", "registry_identity", 1024),
        ("plugin_catalog_snapshots", "registry_identity", 1024),
        ("plugin_versions", "repository", 512),
    ],
)
def test_storage_limits_and_round_trip(engine, migrated, table, field, limit):
    values = {
        "installed_plugins": dict(id="boundary", state="disabled"),
        "plugin_catalog_snapshots": dict(
            generation=1,
            digest="a" * 64,
            generated_at=NOW,
            verified_at=NOW,
            security_notices=[],
            raw=b"{}",
        ),
        "plugin_versions": evidence("plugin_versions"),
    }[table]
    with engine.begin() as connection:
        seed(connection)
        with pytest.raises(DataError, match="value too long"), connection.begin_nested():
            put(connection, table, **(values | {field: "x" * (limit + 1)}))
        put(connection, table, **(values | {field: "x" * limit}))
        assert (
            "x" * limit
            in connection.scalars(
                TABLES[table].select().with_only_columns(TABLES[table].c[field])
            ).all()
        )


def test_release_storage_boundary(schema):
    with schema.begin() as connection:
        check_release_storage_boundary(connection)


@pytest.mark.parametrize("table", IMMUTABLE)
@pytest.mark.parametrize("replica", [False, True])
def test_evidence_refuses_update_delete_and_truncate(schema, table, replica):
    target = TABLES[table]
    with schema.begin() as connection:
        seed(connection, operation=True)
        put(connection, table, **evidence(table))
        before = connection.execute(target.select()).all()
    key = next(iter(target.primary_key.columns)).name
    for statement in (
        f'UPDATE public.{table} SET "{key}"="{key}"',
        f"DELETE FROM public.{table}",
        f"TRUNCATE public.{table} CASCADE",
    ):
        with schema.begin() as connection:
            if replica:
                connection.exec_driver_sql("SET LOCAL session_replication_role=replica")
            with pytest.raises(DBAPIError, match="keeps every record"), connection.begin_nested():
                connection.exec_driver_sql(statement)
            assert connection.execute(target.select()).all() == before


@pytest.mark.parametrize("first,second", STREAM_PAIRS)
@pytest.mark.parametrize("mismatch", ["plugin_id", "channel"])
@pytest.mark.parametrize("replica", [False, True])
def test_stream_owner_guards(schema, first, second, mismatch, replica):
    with schema.begin() as connection:
        if replica:
            connection.exec_driver_sql("SET LOCAL session_replication_role=replica")
        check_stream_ownership(connection, first, second, mismatch)


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("replica", [False, True])
def test_terminal_receipt_refuses_late_chunks(schema, complete, replica):
    with schema.begin() as connection:
        if replica:
            connection.exec_driver_sql("SET LOCAL session_replication_role=replica")
        check_final_receipt(connection, complete)


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_stream_checks_refuse_stale_snapshots(engine, migrated, isolation):
    with engine.begin() as connection:
        seed(connection)
    with engine.connect().execution_options(isolation_level=isolation) as connection:
        with pytest.raises(DBAPIError, match="require read committed"), connection.begin():
            put(connection, CHUNKS, **stream_values(CHUNKS))
    with engine.begin() as connection:
        assert connection.execute(TABLES[CHUNKS].select()).all() == []


ADMISSIONS = (
    ("plugin_operations", {}),
    ("plugin_activation_slot", {}),
    ("plugin_import_operations", {"admission_key": "active"}),
    ("plugin_import_operations", {"admission_key": None}),
    ("plugin_import_operations", {}),
    (PAYLOADS, {}),
    ("plugin_webhook_deliveries", {}),
)


def admission_values(table, overrides, number):
    if table == "plugin_operations":
        return operation_values(str(uuid.uuid4()))
    if table == "plugin_activation_slot":
        operation = OPERATION_ID if number == 0 else OPERATION_ID[:-1] + "2"
        return dict(id=1, operation_id=operation, boot_generation=1, fencing_token=1, candidate={})
    if table == "plugin_import_operations":
        return (
            evidence(table, f"candidate-{number}")
            | dict(status="running", lease_owner=str(number))
            | overrides
        )
    identity = "same-delivery" if table == "plugin_webhook_deliveries" else f"candidate-{number}"
    return evidence(table, identity)


@pytest.mark.parametrize("table,overrides", ADMISSIONS)
def test_competing_admissions_have_one_winner(engine, migrated, table, overrides):
    with engine.begin() as connection:
        seed(connection, operation=True)
        put(
            connection,
            "plugin_operations",
            **(operation_values(OPERATION_ID[:-1] + "2") | {"idempotency_key": "other"}),
        )
        if table == "plugin_operations":
            connection.execute(
                TABLES[table]
                .update()
                .where(TABLES[table].c.id == OPERATION_ID)
                .values(idempotency_key="initial")
            )
    barrier = Barrier(2)

    def compete(number):
        values = admission_values(table, overrides, number)
        barrier.wait(timeout=10)
        try:
            with engine.begin() as connection:
                put(connection, table, **values)
        except IntegrityError:
            return "conflict"
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(compete, range(2))) == ["accepted", "conflict"]


@pytest.mark.parametrize("first,second", STREAM_PAIRS)
def test_competing_stream_owners_have_one_winner(engine, migrated, first, second):
    with engine.begin() as connection:
        seed(connection)
    barrier = Barrier(2)

    def compete(number):
        table, owner = (first, OWNER) if number == 0 else (second, OTHER)
        barrier.wait(timeout=10)
        try:
            with engine.begin() as connection:
                put(connection, table, **stream_values(table, number, plugin_id=owner))
        except DBAPIError as error:
            assert "stream ownership mismatch" in str(error)
            return "conflict"
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(compete, range(2))) == ["accepted", "conflict"]


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize(
    "first,second", [(PAYLOADS, CHUNKS), (CHUNKS, PAYLOADS), (PAYLOADS, PAYLOADS)]
)
def test_finalization_serializes_with_chunks_and_other_receipts(
    engine, migrated, complete, first, second
):
    with engine.begin() as connection:
        seed(connection)
    started = Event()

    def competing_write():
        with engine.begin() as connection:
            started.set()
            if first == CHUNKS:
                put(connection, second, **stream_values(second, 1, complete=complete))
            else:
                error = "already finalized" if second == CHUNKS else "unique constraint"
                with pytest.raises(DBAPIError, match=error), connection.begin_nested():
                    put(connection, second, **stream_values(second, 1))

    with ThreadPoolExecutor(max_workers=1) as workers:
        with engine.begin() as connection:
            extra = {"complete": complete} if first == PAYLOADS else {}
            put(connection, first, **stream_values(first, **extra))
            future = workers.submit(competing_write)
            assert started.wait(timeout=10)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        future.result(timeout=10)
    with engine.begin() as connection:
        chunks = TABLES[CHUNKS]
        before = connection.execute(chunks.select()).all()
        assert len(before) == int(first == CHUNKS)
        assert len(connection.execute(TABLES[PAYLOADS].select()).all()) == 1
        with pytest.raises(DBAPIError, match="already finalized"), connection.begin_nested():
            put(connection, CHUNKS, **stream_values(CHUNKS, 2))
        assert connection.execute(chunks.select()).all() == before


@pytest.mark.parametrize("action", ["ownership", "finalization", "update", "delete"])
def test_stream_guards_ignore_shadow_relations_and_operators(schema, action):
    chunks, payloads = TABLES[CHUNKS], TABLES[PAYLOADS]
    with schema.begin() as connection:
        seed(connection)
        first = CHUNKS if action == "ownership" else PAYLOADS
        put(connection, first, **stream_values(first))
        before = {table: connection.execute(table.select()).all() for table in (chunks, payloads)}
        connection.exec_driver_sql("CREATE SCHEMA shadow")
        for table in (chunks, payloads):
            connection.exec_driver_sql(
                f"CREATE TABLE shadow.{table.name} (LIKE public.{table.name} INCLUDING ALL)"
            )
        connection.exec_driver_sql(
            "CREATE FUNCTION shadow.compare_text(text,text) RETURNS boolean "
            "LANGUAGE sql IMMUTABLE AS 'SELECT false'"
        )
        operator = "=" if action == "finalization" else "<>"
        connection.exec_driver_sql(
            f"CREATE OPERATOR shadow.{operator} "
            "(FUNCTION=shadow.compare_text, LEFTARG=text, RIGHTARG=text)"
        )
        connection.exec_driver_sql("SET LOCAL search_path=shadow,public,pg_catalog")
        connection.execution_options(schema_translate_map={None: "public"})
        if action in {"ownership", "finalization"}:
            owner = OTHER if action == "ownership" else OWNER
            statement = chunks.insert().values(**stream_values(CHUNKS, 1, plugin_id=owner))
            message = "ownership mismatch" if action == "ownership" else "already finalized"
        else:
            statement = (
                payloads.update().values(body=b"changed")
                if action == "update"
                else payloads.delete()
            )
            message = action.upper() + " refused"
        with pytest.raises(DBAPIError, match=message), connection.begin_nested():
            connection.execute(statement)
        assert {
            table: connection.execute(table.select()).all() for table in (chunks, payloads)
        } == before


@pytest.mark.parametrize("fresh", [False, True])
def test_upgrade_binds_guards_to_public_oids_under_shadow_path(engine, alembic_config, fresh):
    if not fresh:
        command.upgrade(alembic_config, CORE_HEAD)
    with engine.begin() as connection:
        create_shadow_guards(connection)
        if fresh:
            database = connection.dialect.identifier_preparer.quote(
                connection.exec_driver_sql("SELECT current_database()").scalar_one()
            )
            connection.exec_driver_sql(
                f"ALTER DATABASE {database} SET search_path TO shadow, public"
            )
        else:
            connection.exec_driver_sql("SET LOCAL search_path=shadow,public,pg_catalog")
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
    if fresh:
        engine.dispose()
        command.upgrade(alembic_config, "head")
    with engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL search_path=shadow,public,pg_catalog")
        check_public_guard_oids(connection, metric_history=fresh)


def create_shadow_guards(connection, *, shadow_relation=True):
    connection.exec_driver_sql("CREATE SCHEMA shadow")
    if shadow_relation:
        connection.exec_driver_sql("CREATE TABLE shadow.plugin_records (id integer)")
    for function in ("healthos_refuse_change", "healthos_plugin_stream_owner"):
        connection.exec_driver_sql(
            f"CREATE FUNCTION shadow.{function}() RETURNS trigger LANGUAGE plpgsql "
            "AS 'BEGIN RETURN OLD; END'"
        )


def check_public_guard_oids(connection, *, shadow_relation=True, metric_history=True):
    assert connection.exec_driver_sql("SELECT current_schema()").scalar_one() == "shadow"
    rows = connection.exec_driver_sql(
        "SELECT c.relname,t.tgname,t.tgenabled::text,t.tgfoid,"
        "pg_catalog.to_regprocedure('public.healthos_refuse_change()')::oid,"
        "pg_catalog.to_regprocedure('public.healthos_plugin_stream_owner()')::oid "
        "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND pg_catalog.starts_with(c.relname::text, 'plugin_') "
        "AND NOT t.tgisinternal"
    ).all()
    metric_rows = [row for row in rows if row.relname == "plugin_metric_results"]
    assert len(metric_rows) == (2 if metric_history else 0)
    assert len(rows) - len(metric_rows) == 2 * len(IMMUTABLE)
    for table, trigger, enabled, actual, refuse_change, stream_owner in rows:
        stream = table in {PAYLOADS, CHUNKS} and trigger.endswith("_append_only")
        assert enabled == "A" and actual == (stream_owner if stream else refuse_change)
    assert connection.exec_driver_sql(
        "SELECT prosecdef, proconfig FROM pg_catalog.pg_proc "
        "WHERE oid=pg_catalog.to_regprocedure('public.healthos_plugin_stream_owner()')"
    ).one() == (False, ["search_path=pg_catalog, pg_temp"])
    assert set(TABLES) <= set(inspect(connection).get_table_names(schema="public"))
    assert inspect(connection).get_table_names(schema="shadow") == (
        ["plugin_records"] if shadow_relation else []
    )
    assert (
        connection.exec_driver_sql(
            "SELECT count(*) FROM pg_catalog.pg_trigger "
            "WHERE tgrelid IN (pg_catalog.to_regclass('shadow.plugin_records'), "
            "pg_catalog.to_regclass('pg_temp.plugin_records'))"
        ).scalar_one()
        == 0
    )


@pytest.mark.parametrize("shadow_relation", [False, True])
@pytest.mark.parametrize("temporary_relation", [False, True])
def test_create_all_binds_guards_to_public_oids_under_shadow_path(
    engine, shadow_relation, temporary_relation
):
    with engine.begin() as connection:
        create_shadow_guards(connection, shadow_relation=shadow_relation)
        if temporary_relation:
            connection.exec_driver_sql("CREATE TEMP TABLE plugin_records (id integer)")
        connection.exec_driver_sql("SET LOCAL search_path=shadow,public,pg_catalog")
        before = connection.exec_driver_sql("SHOW search_path").scalar_one()
        Base.metadata.create_all(connection)
        assert connection.exec_driver_sql("SHOW search_path").scalar_one() == before
        assert connection.schema_for_object(TABLES["plugin_records"]) is None
        check_public_guard_oids(connection, shadow_relation=shadow_relation)


def test_create_all_restores_namespace_after_ddl_failure(engine):
    with engine.begin() as connection:
        create_shadow_guards(connection)
        connection.exec_driver_sql("SET LOCAL search_path=shadow,public,pg_catalog")
        connection.execution_options(schema_translate_map={None: "shadow"})
        before = connection.exec_driver_sql("SHOW search_path").scalar_one()
        records = TABLES["plugin_records"]
        # The public FK targets have yet to be created.
        with pytest.raises(
            DBAPIError,
            match=r"public\.(installed_plugins|plugin_payloads|plugin_import_operations)",
        ):
            Base.metadata.create_all(connection, tables=[records])
        assert connection.exec_driver_sql("SHOW search_path").scalar_one() == before
        assert connection.schema_for_object(records) == "shadow"
        assert not inspect(connection).has_table(records.name, schema="public")


def current_core_triggers(connection):
    return connection.exec_driver_sql(
        "SELECT t.oid,t.tgname,t.tgenabled::text,t.tgfoid,pg_get_triggerdef(t.oid) "
        "FROM pg_trigger t WHERE t.tgrelid IN "
        "('raw_health_data'::regclass,'raw_health_data_versions'::regclass) ORDER BY t.oid"
    ).all()


def core_triggers_besides_step_packets(connection, before):
    """The core triggers at head, once 0050's step packet triggers, the foreign key triggers
    of 0051's raw_health_data_seen and 0053's pending misses, and 0063's civil-day index
    triggers (two sync triggers and its foreign key's two) are found and set apart.

    0050 adds disposable step packet triggers to ``raw_health_data``; every earlier core
    trigger must come through the plugin chain, 0050 and 0051 unchanged (same oid and
    definition).
    """
    found = current_core_triggers(connection)
    added = {row.tgname for row in found} - {row.tgname for row in before}
    assert added == step_packet_triggers(
        {"raw_health_data", "raw_health_data_versions"}
    ) | raw_seen_foreign_key_triggers(connection) | daily_validity_core_triggers(connection)
    return same_objects_at_head(
        connection, [row for row in found if row.tgname not in added], before
    )


def same_objects_at_head(connection, found, before):
    """``found`` with each trigger 0059 replaces in place checked against its 0059 definition
    and its earlier object (same oid, function and enabled state), then shown as before."""
    kept, replaced = selected_replaced_core_triggers(connection, found)
    earlier = {row.tgname: row for row in before}
    for oid, name, enabled, function in replaced:
        row = earlier[name]
        assert (row.oid, row.tgname, row.tgenabled, row.tgfoid) == (oid, name, enabled, function)
    shown = {name for _, name, _, _ in replaced}
    return sorted([*kept, *(row for row in before if row.tgname in shown)], key=lambda row: row.oid)


def test_populated_core_upgrade_and_empty_plugin_downgrade(engine, alembic_config):
    command.upgrade(alembic_config, CORE_HEAD)
    with engine.begin() as connection:
        seed_core_evidence(connection)
        before = core_evidence(connection)
        triggers = current_core_triggers(connection)
        provider = next(
            c for c in inspect(connection).get_columns("steps") if c["name"] == "provider"
        )
    assert triggers and all(len(rows) == 1 for rows in before)
    command.upgrade(alembic_config, RECEIVER_GRANTS)
    with engine.begin() as connection:
        assert core_evidence(connection) == before
        assert current_core_triggers(connection) == triggers
        # The delivery lookup index arrived at 0046 and the read source audit column at 0057.
        differences = plugin_schema_diff(connection)
        assert len(differences) == 2
        assert {(change[0], change[-1].table.name, change[-1].name) for change in differences} == {
            ("add_index", "plugin_event_deliveries", "ix_plugin_event_delivery_queue"),
            ("add_column", "plugin_audit", "read_source_host"),
        }
        assert (
            next(c for c in inspect(connection).get_columns("steps") if c["name"] == "provider")[
                "type"
            ].length
            == provider["type"].length
        )
        check_core_guards(connection)
    command.upgrade(alembic_config, HEAD)
    with engine.begin() as connection:
        assert plugin_schema_diff(connection) == []
        assert core_evidence(connection) == before
        assert core_triggers_besides_step_packets(connection, triggers) == triggers
    command.downgrade(alembic_config, CORE_HEAD)
    with engine.begin() as connection:
        assert core_evidence(connection) == before
        assert current_core_triggers(connection) == triggers
        assert not set(TABLES) & set(inspect(connection).get_table_names())
        check_core_guards(connection)


def test_downgrade_refuses_without_dropping_populated_plugin_objects(engine, migrated):
    with engine.begin() as connection:
        seed(connection, operation=True)
        put(connection, "plugin_applied_revisions", **evidence("plugin_applied_revisions"))
        before = connection.execute(TABLES["plugin_applied_revisions"].select()).all()
    with pytest.raises(RuntimeError, match="holds evidence; downgrade refused"):
        command.downgrade(migrated, CORE_HEAD)
    with engine.begin() as connection:
        assert connection.execute(TABLES["plugin_applied_revisions"].select()).all() == before
        assert set(TABLES) <= set(inspect(connection).get_table_names())
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == HEAD
        )


def test_receiver_grant_digest_migration_on_postgresql(engine, alembic_config):
    check_receiver_grant_digest_migration(alembic_config, engine)


@pytest.mark.parametrize(
    "isolation,message",
    [
        ("READ COMMITTED", "holds evidence; downgrade refused"),
        ("REPEATABLE READ", "downgrade requires READ COMMITTED"),
        ("SERIALIZABLE", "downgrade requires READ COMMITTED"),
    ],
)
def test_downgrade_preserves_evidence_committed_after_planning(
    engine, alembic_config, isolation, message
):
    command.upgrade(alembic_config, revision.revision)
    records = TABLES["plugin_records"]
    with engine.connect().execution_options(isolation_level=isolation) as downgrade:
        with downgrade.begin():
            context = MigrationContext.configure(downgrade)
            assert context.get_current_heads() == (revision.revision,)
            assert downgrade.execute(records.select()).all() == []
            with engine.begin() as writer:
                seed(writer)
                put(writer, records.name, **evidence(records.name))
                before = writer.execute(records.select()).all()
            with pytest.raises(RuntimeError, match=message), Operations.context(context):
                revision.downgrade()
    with engine.connect() as connection:
        assert connection.execute(records.select()).all() == before
        assert MigrationContext.configure(connection).get_current_heads() == (revision.revision,)
        assert set(TABLES) <= set(inspect(connection).get_table_names())


def test_unresolvable_stamp_refuses_without_mutation(engine, alembic_config):
    stamp = "unknown_revision"
    command.upgrade(alembic_config, CORE_HEAD)
    with engine.begin() as connection:
        seed_core_evidence(connection)
        before, triggers = core_evidence(connection), current_core_triggers(connection)
        connection.execute(text("UPDATE alembic_version SET version_num=:stamp"), {"stamp": stamp})
    with pytest.raises(CommandError, match=f"Can't locate revision identified by '{stamp}'"):
        command.upgrade(alembic_config, "head")
    with engine.begin() as connection:
        assert not set(TABLES) & set(inspect(connection).get_table_names())
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == stamp
        )
        assert core_evidence(connection) == before and current_core_triggers(connection) == triggers
        check_core_guards(connection)


def test_legacy_placeholder_without_apple_archive_preserves_core_evidence(engine, alembic_config):
    command.upgrade(alembic_config, LEGACY_STAMPS[LEGACY_PLACEHOLDER])
    with engine.begin() as connection:
        seed_core_evidence(connection)
        before, triggers = core_evidence(connection), current_core_triggers(connection)
        assert not APPLE_TABLES & set(inspect(connection).get_table_names())
        set_stamp(connection, LEGACY_PLACEHOLDER)
    command.upgrade(alembic_config, "head")
    with engine.begin() as connection:
        assert MigrationContext.configure(connection).get_current_heads() == (HEAD,)
        assert APPLE_TABLES <= set(inspect(connection).get_table_names())
        assert core_evidence(connection) == before
        # Later core revisions add triggers; every earlier one keeps its object and definition
        # (0059 replaces one in place with its own definition).
        assert set(triggers) <= set(
            same_objects_at_head(connection, current_core_triggers(connection), triggers)
        )
        check_core_guards(connection)


def check_default_privileges(connection, runtime):
    for table in ("projection", "alembic_version"):
        for privilege in (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        ):
            assert (
                connection.scalar(
                    text("SELECT has_table_privilege(:role,:table,:privilege)"),
                    dict(
                        role=runtime,
                        table=f"healthos_plugins.plg_example__daily_{table}",
                        privilege=privilege,
                    ),
                )
                is False
            )
    for privilege in ("USAGE", "SELECT", "UPDATE"):
        assert (
            connection.scalar(
                text("SELECT has_sequence_privilege(:role,:sequence,:privilege)"),
                dict(
                    role=runtime,
                    sequence="healthos_plugins.plg_example__daily_projection_id_seq",
                    privilege=privilege,
                ),
            )
            is False
        )


def check_projection_grants(connection, runtime, helper):
    connection.exec_driver_sql(f"SET LOCAL ROLE {helper}")
    connection.exec_driver_sql(
        "CREATE TABLE healthos_plugins.plg_example__daily_projection "
        "(id serial PRIMARY KEY, value integer NOT NULL)"
    )
    version = "healthos_plugins.plg_example__daily_alembic_version"
    projection = "healthos_plugins.plg_example__daily_projection"
    connection.exec_driver_sql(f"CREATE TABLE {version} (version_num varchar(32) PRIMARY KEY)")
    connection.exec_driver_sql(f"INSERT INTO {version} VALUES ('v1')")
    check_default_privileges(connection, runtime)
    connection.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {projection} TO {runtime}")
    connection.exec_driver_sql(f"GRANT USAGE, SELECT ON SEQUENCE {projection}_id_seq TO {runtime}")
    connection.exec_driver_sql(f"GRANT SELECT ON {version} TO {runtime}")
    connection.exec_driver_sql("RESET ROLE")
    connection.exec_driver_sql(f"SET LOCAL ROLE {runtime}")
    assert connection.exec_driver_sql(f"SELECT version_num FROM {version}").scalar_one() == "v1"
    assert (
        connection.exec_driver_sql(
            f"INSERT INTO {projection} (value) VALUES (7) RETURNING id"
        ).scalar_one()
        == 1
    )
    for statement in (
        f"INSERT INTO {version} VALUES ('v2')",
        f"UPDATE {version} SET version_num='v2'",
        f"DELETE FROM {version}",
        f"TRUNCATE {version}",
        "INSERT INTO public.plugin_applied_revisions DEFAULT VALUES",
        "UPDATE public.plugin_applied_revisions SET sha256='changed'",
        "DELETE FROM public.plugin_applied_revisions",
        "TRUNCATE public.plugin_applied_revisions",
    ):
        with pytest.raises(DBAPIError, match="permission denied"), connection.begin_nested():
            connection.exec_driver_sql(statement)
    connection.exec_driver_sql("RESET ROLE")


def check_helper_cannot_modify_core(connection, helper):
    connection.exec_driver_sql(f"SET LOCAL ROLE {helper}")
    put(connection, "plugin_applied_revisions", **evidence("plugin_applied_revisions"))
    assert (
        connection.exec_driver_sql(
            "SELECT revision FROM public.plugin_applied_revisions"
        ).scalar_one()
        == "first"
    )
    for statement in (
        "UPDATE public.plugin_applied_revisions SET sha256='changed'",
        "DELETE FROM public.plugin_applied_revisions",
        "TRUNCATE public.plugin_applied_revisions",
        "INSERT INTO public.plugin_payloads DEFAULT VALUES",
        "CREATE TABLE public.disallowed (id integer)",
    ):
        with pytest.raises(DBAPIError, match="permission denied"), connection.begin_nested():
            connection.exec_driver_sql(statement)
    for table, trigger in (
        ("raw_health_data", "raw_health_data_no_delete"),
        ("plugin_payloads", "plugin_payloads_append_only"),
        ("plugin_applied_revisions", "plugin_applied_revisions_append_only"),
    ):
        assert not connection.scalar(
            text("SELECT has_table_privilege(current_user, :table, 'TRIGGER')"),
            {"table": f"public.{table}"},
        )
        with pytest.raises(DBAPIError, match="must be owner"), connection.begin_nested():
            connection.exec_driver_sql(f"ALTER TABLE public.{table} DISABLE TRIGGER {trigger}")
    for function in ("healthos_refuse_change", "healthos_plugin_stream_owner"):
        with pytest.raises(DBAPIError, match="must be owner"), connection.begin_nested():
            connection.exec_driver_sql(f"ALTER FUNCTION public.{function}() SECURITY DEFINER")
    connection.exec_driver_sql("RESET ROLE")


def test_role_grant_assumptions(engine, migrated):
    """P18 owns provisioning; exercise the actual privileges needed by the two roles."""
    runtime = "plugin_test_" + uuid.uuid4().hex[:12]
    helper = runtime + "_ddl"
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE ROLE {runtime} NOINHERIT")
        connection.exec_driver_sql(f"CREATE ROLE {helper} NOINHERIT")
    try:
        with engine.begin() as connection:
            seed(connection, operation=True)
            connection.exec_driver_sql("CREATE SCHEMA healthos_plugins")
            connection.exec_driver_sql(
                f"GRANT USAGE, CREATE ON SCHEMA healthos_plugins TO {helper}"
            )
            connection.exec_driver_sql(
                f"GRANT USAGE ON SCHEMA public, healthos_plugins TO {runtime}, {helper}"
            )
            connection.exec_driver_sql(
                f"GRANT SELECT, INSERT ON public.plugin_applied_revisions TO {helper}"
            )
            connection.exec_driver_sql(
                f"GRANT SELECT ON public.plugin_applied_revisions TO {runtime}"
            )
            check_projection_grants(connection, runtime, helper)
            check_helper_cannot_modify_core(connection, helper)
            connection.exec_driver_sql(
                "GRANT SELECT, INSERT ON public.plugin_payloads, public.plugin_payload_chunks "
                f"TO {runtime}"
            )
            connection.exec_driver_sql(f"SET LOCAL ROLE {runtime}")
            put(connection, CHUNKS, **stream_values(CHUNKS))
            put(connection, PAYLOADS, **stream_values(PAYLOADS))
            with pytest.raises(DBAPIError, match="already finalized"), connection.begin_nested():
                put(connection, CHUNKS, **stream_values(CHUNKS, 1))
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP OWNED BY {helper}, {runtime}")
            connection.exec_driver_sql(f"DROP ROLE {helper}, {runtime}")
