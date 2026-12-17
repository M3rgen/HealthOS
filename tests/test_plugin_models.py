"""Plugin integrity through ordinary metadata creation and on migrated SQLite."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import String, create_engine, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from app.core.plugin_manifest import validate_index, validate_manifest
from app.core.plugin_validation import PluginValidationError
from app.db.base import Base
from app.models import plugin_archive, plugins
from app.models.plugin_archive import PluginRecord
from migrations.versions import plugin_v1_tables as revision

NOW = datetime(2026, 1, 1, tzinfo=UTC)
OWNER = "example.daily"
OTHER = "other.daily"
OPERATION_ID = "00000000-0000-0000-0000-000000000001"
TABLES = {t.name: t for t in (*plugins.TABLES, *plugin_archive.TABLES)}
IMMUTABLE = (*plugins.GUARDS.immutable_tables, *plugin_archive.GUARDS.immutable_tables)
NATIVE_LINKS = (
    ("plugin_records", "payload", "plugin_payloads"),
    ("plugin_records", "import", "plugin_import_operations"),
    ("plugin_observations", "record", "plugin_records"),
    ("plugin_observations", "payload", "plugin_payloads"),
    ("plugin_observations", "import", "plugin_import_operations"),
    ("plugin_webhook_deliveries", "payload", "plugin_payloads"),
    ("plugin_webhook_deliveries", "import", "plugin_import_operations"),
)
LEGACY_LINKS = NATIVE_LINKS[:5]
PAYLOADS = "plugin_payloads"
CHUNKS = "plugin_payload_chunks"
STREAM_PAIRS = ((CHUNKS, PAYLOADS), (PAYLOADS, CHUNKS), (CHUNKS, CHUNKS))
LONGEST_RELEASE_VERSION = "1.2.3+" + "a" * 121
# Migration 0062 refuses a conflict on these tables' declared keys before REPLACE deletes.
REPLACEMENT_GUARDED = frozenset(
    {
        "plugin_applied_revisions",
        "plugin_audit",
        "plugin_event_outbox",
        "plugin_payload_chunks",
        "plugin_versions",
    }
)


def evidence(table: str, identity: str = "first", owner: str = OWNER) -> dict:
    common = dict(id=identity, plugin_id=owner)
    channel = dict(channel="daily")
    if table == PAYLOADS:
        return (
            common
            | channel
            | dict(
                source="http",
                media_type="application/json",
                headers={},
                body=b"{}",
                body_sha256="a" * 64,
                body_size=2,
                complete=True,
            )
        )
    if table == CHUNKS:
        return dict(
            plugin_id=owner,
            channel="daily",
            stream_id="stream",
            ordinal=0,
            body=b"{}",
            sha256="a" * 64,
            size_bytes=2,
        )
    if table == "plugin_records":
        return (
            common
            | channel
            | dict(kind="steps", source_key=identity, content_hash="a" * 64, body=None)
        )
    if table == "plugin_legacy_archives":
        return (
            common
            | channel
            | dict(
                evidence_type="record",
                legacy_table="previous_evidence",
                legacy_pk=identity,
                kind="metric",
                source_key=identity,
                content_hash="a" * 64,
                canonical_record_id=identity,
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )
    if table == "plugin_import_operations":
        return common | channel | dict(status="succeeded", progress={})
    if table == "plugin_observations":
        return common | dict(event="delivery", details={})
    if table == "plugin_webhook_deliveries":
        return dict(plugin_id=owner, source="http", delivery_id=identity, status="received")
    if table == "plugin_versions":
        return dict(
            plugin_id=owner,
            version="1.2.3",
            repository="https://github.com/example/daily",
            tag="v1.2.3",
            commit="a" * 40,
            archive_sha256="a" * 64,
            manifest_sha256="b" * 64,
            manifest={},
            migrations=[{"path": "migrations/rev.py", "sha256": "c" * 64}],
            publisher={},
            directory_generation=1,
            checker_version="checker",
        )
    if table == "plugin_applied_revisions":
        return dict(
            plugin_id=owner,
            revision=identity,
            parents=[],
            path="migrations/rev.py",
            sha256="c" * 64,
            operation_id=OPERATION_ID,
        )
    if table == "plugin_audit":
        return common | dict(
            operation_id=OPERATION_ID,
            actor_category="local",
            action="install",
            result="success",
            changed_keys=[],
        )
    if table == "plugin_event_outbox":
        return dict(id=identity, source="example", window_start=NOW, window_stop=NOW, counts={})
    raise ValueError(table)


def put(connection: Connection, table: str, **values):
    return connection.execute(TABLES[table].insert().values(**values))


def seed(connection: Connection, *, operation: bool = False) -> None:
    for owner in (OWNER, OTHER):
        put(connection, "installed_plugins", id=owner, state="disabled", registry_identity="off")
    if operation:
        put(connection, "plugin_operations", **operation_values())


def operation_values(identity: str = OPERATION_ID) -> dict:
    return dict(
        id=identity,
        plugin_id=OWNER,
        actor="local",
        action="install",
        idempotency_key="request",
        request_sha256="a" * 64,
        candidate={},
        before_generation=0,
        desired_generation=1,
        stage="staged",
        status="pending",
    )


def reject(connection: Connection, table: str, values: dict, match: str | None = None) -> None:
    with pytest.raises(IntegrityError, match=match), connection.begin_nested():
        put(connection, table, **values)


@pytest.fixture(params=["model", "migration"])
def plugin_database(request, tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config

    from app.core.config import get_settings

    url = f"sqlite:///{tmp_path / 'plugin.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        if request.param == "model":
            Base.metadata.create_all(engine)
        else:
            command.upgrade(Config("alembic.ini"), "head")
        engine.dispose()
        yield engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_fresh_connections_and_plugin_inventory(plugin_database):
    with plugin_database.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA recursive_triggers").scalar_one() == 1
        assert set(TABLES) == {
            table.name for table in revision.plugin_metadata(False).tables.values()
        }
        names = set(inspect(connection).get_table_names())
        assert set(TABLES) <= names
        assert not {"plugin_migration_receipts", "plugin_archive_rowids"} & names
        assert "etag" not in {
            c["name"] for c in inspect(connection).get_columns("plugin_catalog_snapshots")
        }


@pytest.mark.parametrize(
    "table,name,predicate",
    [
        (PAYLOADS, "uq_plugin_payloads_body", "stream_id IS NULL AND complete"),
        (
            "plugin_import_operations",
            "uq_plugin_import_operations_live",
            "status IN ('pending', 'running')",
        ),
    ],
)
def test_partial_unique_indexes_keep_sqlite_predicates(plugin_database, table, name, predicate):
    with plugin_database.connect() as connection:
        index = next(
            index for index in inspect(connection).get_indexes(table) if index["name"] == name
        )
        assert index["unique"]
        assert str(index["dialect_options"]["sqlite_where"]) == predicate


async def test_fresh_async_sqlite_write_connection_enables_guards(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async-model.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await engine.dispose()
        async with engine.connect() as connection:
            for pragma in ("foreign_keys", "recursive_triggers"):
                assert (await connection.exec_driver_sql(f"PRAGMA {pragma}")).scalar_one() == 1
    finally:
        await engine.dispose()


def test_raw_insert_uses_disabled_server_default(plugin_database):
    with plugin_database.begin() as connection:
        put(connection, "installed_plugins", id=OWNER, state="staged", registry_identity="off")
        assert connection.exec_driver_sql("SELECT enabled FROM installed_plugins").scalar_one() == 0
    with Session(plugin_database) as session:
        item = session.get(plugins.InstalledPlugin, OWNER)
        assert item is not None and item.enabled is False


def check_durable_state(connection: Connection) -> None:
    seed(connection, operation=True)
    reject(
        connection, "plugin_operations", operation_values("00000000-0000-0000-0000-000000000002")
    )
    # The conflicting idempotency key is still available to another actor or action.
    same_key = operation_values()
    for suffix, scope in (
        ("2", {"actor": "other"}),
        ("3", {"action": "update"}),
        ("4", {"plugin_id": OTHER}),
    ):
        identity = OPERATION_ID[:-1] + suffix
        put(connection, "plugin_operations", **(same_key | {"id": identity} | scope))
    slot = dict(id=1, operation_id=OPERATION_ID, candidate={}, boot_generation=1, fencing_token=1)
    put(connection, "plugin_activation_slot", **slot)
    reject(connection, "plugin_activation_slot", slot | {"operation_id": OPERATION_ID[:-1] + "2"})
    reject(
        connection,
        "plugin_activation_slot",
        slot | {"id": 2, "operation_id": OPERATION_ID[:-1] + "2"},
    )
    handoff = dict(
        operation_id=OPERATION_ID,
        boot_generation=1,
        armed_at=NOW,
        original_expiry=NOW + timedelta(seconds=120),
        deadline=NOW + timedelta(seconds=120),
    )
    reject(
        connection, "plugin_restart_sessions", handoff | {"session_hash": "a" * 64, "deadline": NOW}
    )
    reject(
        connection,
        "plugin_restart_sessions",
        handoff | {"session_hash": "a" * 64, "deadline": NOW + timedelta(seconds=121)},
    )
    put(connection, "plugin_restart_sessions", **handoff, session_hash="a" * 64)
    reject(connection, "plugin_restart_sessions", handoff | {"session_hash": "b" * 64})


def test_durable_operation_activation_and_restart_constraints(plugin_database):
    with plugin_database.begin() as connection:
        check_durable_state(connection)


def check_native_links(connection: Connection, table: str, role: str, parent: str) -> None:
    seed(connection)
    put(connection, parent, **evidence(parent, "parent"))
    key = f"{role}_id"
    put(connection, table, **evidence(table, "valid"), **{key: "parent"})
    put(connection, table, **evidence(table, "nullable", OTHER))
    reject(connection, table, evidence(table, "wrong-owner", OTHER) | {key: "parent"})
    reject(connection, table, evidence(table, "missing") | {key: "missing"})


@pytest.mark.parametrize("table,role,parent", NATIVE_LINKS)
def test_native_evidence_uses_same_owner(plugin_database, table, role, parent):
    with plugin_database.begin() as connection:
        check_native_links(connection, table, role, parent)


def check_legacy_links(connection: Connection, table: str, role: str, parent: str) -> None:
    seed(connection)
    put(connection, parent, **evidence(parent, "native"))
    native_id, legacy_id, discriminator = f"{role}_id", f"legacy_{role}_id", f"legacy_{role}_type"
    for identity, owner, kind in (
        ("right", OWNER, role),
        ("foreign", OTHER, role),
        ("wrong-type", OWNER, "source"),
    ):
        item = evidence("plugin_legacy_archives", identity, owner) | {"evidence_type": kind}
        put(connection, "plugin_legacy_archives", **item)
    put(connection, table, **evidence(table, "adopted"), **{legacy_id: "right"})
    put(connection, table, **evidence(table, "native-only"), **{native_id: "native"})
    put(connection, table, **evidence(table, "nullable"), **{native_id: None, legacy_id: None})
    invalid = evidence(table, "invalid")
    for identity in ("foreign", "wrong-type", "missing"):
        reject(connection, table, invalid | {legacy_id: identity}, "foreign key|FOREIGN KEY")
    reject(
        connection,
        table,
        invalid | {legacy_id: "right", native_id: "native"},
        f"ck_{table}_{role}_single_store",
    )
    reject(
        connection,
        table,
        invalid | {legacy_id: "wrong-type", discriminator: "source"},
        f"ck_{table}_{discriminator}",
    )
    reject(
        connection,
        table,
        invalid | {legacy_id: "wrong-type", discriminator: None},
        f"{discriminator}|NOT NULL",
    )


@pytest.mark.parametrize("table,role,parent", LEGACY_LINKS)
def test_all_typed_legacy_links(plugin_database, table, role, parent):
    with plugin_database.begin() as connection:
        check_legacy_links(connection, table, role, parent)


def check_operation_owner(connection: Connection, table: str) -> None:
    seed(connection, operation=True)
    put(connection, table, **evidence(table))
    item = evidence(table, "wrong-owner", OTHER)
    reject(connection, table, item)
    if table == "plugin_audit":
        reject(connection, table, item | {"plugin_id": None})
        for identity, owner in (("no-operation", OTHER), ("global", None)):
            put(connection, table, **(item | dict(id=identity, plugin_id=owner, operation_id=None)))


@pytest.mark.parametrize("table", ["plugin_audit", "plugin_applied_revisions"])
def test_operation_references_are_plugin_scoped(plugin_database, table):
    with plugin_database.begin() as connection:
        check_operation_owner(connection, table)


def check_mapping_storage(connection: Connection) -> None:
    seed(connection)
    table = TABLES["plugin_legacy_archives"]
    key = "s" * 255
    assert isinstance(table.c.legacy_pk.type, String) and table.c.legacy_pk.type.length == 255
    valid = evidence(table.name) | dict(legacy_pk=key, kind="metric", evidence_type="source")
    put(connection, table.name, **valid)
    assert connection.scalar(select(table.c.legacy_pk)) == key
    for value in ("invalid", None):
        reject(connection, table.name, evidence(table.name, "bad") | {"evidence_type": value})


def test_mapping_type_enum_and_full_source_key(plugin_database):
    with plugin_database.begin() as connection:
        check_mapping_storage(connection)


def check_import_uniqueness(connection: Connection, status: str, key: dict) -> None:
    seed(connection)
    name = "plugin_import_operations"
    first = evidence(name) | {"status": status} | key
    put(connection, name, **first)
    reject(connection, name, first | {"id": "second"})
    table = TABLES[name]
    connection.execute(table.update().values(status="succeeded", admission_key=None))
    put(connection, name, **(first | {"id": "second"}))
    put(connection, name, **(first | {"id": "other-channel", "channel": "other"}))
    put(connection, name, **(first | {"id": "other-plugin", "plugin_id": OTHER}))


@pytest.mark.parametrize("status", ["pending", "running"])
@pytest.mark.parametrize("key", [{}, {"admission_key": None}, {"admission_key": "active"}])
def test_import_admission_is_unique_with_or_without_key(plugin_database, status, key):
    with plugin_database.begin() as connection:
        check_import_uniqueness(connection, status, key)


def check_payload_deduplication(connection: Connection, complete: bool) -> None:
    seed(connection)
    values = evidence(PAYLOADS) | {"complete": complete}
    put(connection, PAYLOADS, **values)
    duplicate = values | {"id": "duplicate"}
    if complete:
        reject(connection, PAYLOADS, duplicate)
        insert = sqlite_insert if connection.dialect.name == "sqlite" else postgresql_insert
        target = TABLES[PAYLOADS]
        result = connection.execute(
            insert(target)
            .values(**duplicate)
            .on_conflict_do_nothing(
                index_elements=[
                    target.c[key] for key in ("plugin_id", "channel", "source", "body_sha256")
                ],
                index_where=text("stream_id IS NULL AND complete"),
            )
            .returning(target.c.id)
        )
        assert result.all() == []
    else:
        put(connection, PAYLOADS, **duplicate)
    for overrides in (
        dict(id="channel", channel="other"),
        dict(id="source", source="file"),
        dict(id="owner", plugin_id=OTHER),
    ):
        put(connection, PAYLOADS, **(values | overrides))
    for identity, finished in (("failed", False), ("finished", True), ("retry", False)):
        put(
            connection,
            PAYLOADS,
            **(values | dict(id=identity, stream_id=identity, complete=finished)),
        )
    reject(connection, PAYLOADS, values | dict(id="second-receipt", stream_id="failed"))
    assert len(connection.execute(TABLES[PAYLOADS].select()).all()) == (7 if complete else 8)


@pytest.mark.parametrize("complete", [False, True])
def test_only_complete_nonstream_payloads_deduplicate(plugin_database, complete):
    with plugin_database.begin() as connection:
        check_payload_deduplication(connection, complete)


def test_records_keep_json_null_and_version_identity(plugin_database):
    with plugin_database.begin() as connection:
        seed(connection)
        record = evidence("plugin_records")
        put(connection, "plugin_records", **record)
        reject(connection, "plugin_records", record | {"id": "duplicate"})
        put(connection, "plugin_records", **(record | dict(id="new", content_hash="b" * 64)))
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM plugin_records WHERE body IS NULL"
            ).scalar_one()
            == 0
        )
    with Session(plugin_database) as session:
        assert session.scalars(select(PluginRecord.body)).all() == [None, None]


def stream_values(table: str, ordinal: int = 0, **overrides) -> dict:
    item = evidence(table, f"receipt-{ordinal}") | {"stream_id": "stream"}
    if table == CHUNKS:
        item["ordinal"] = ordinal
    return item | overrides


def check_stream_ownership(connection: Connection, first: str, second: str, mismatch: str) -> None:
    seed(connection)
    put(connection, first, **stream_values(first))
    valid = stream_values(second, 1)
    wrong_value = OTHER if mismatch == "plugin_id" else "other"
    with pytest.raises(DBAPIError, match="stream ownership mismatch"), connection.begin_nested():
        put(connection, second, **(valid | {mismatch: wrong_value}))
    if first == PAYLOADS and second == CHUNKS:
        with pytest.raises(DBAPIError, match="already finalized"), connection.begin_nested():
            put(connection, second, **valid)
    else:
        put(connection, second, **valid)


def check_final_receipt(connection: Connection, complete: bool) -> None:
    seed(connection)
    put(connection, CHUNKS, **stream_values(CHUNKS))
    put(connection, PAYLOADS, **stream_values(PAYLOADS, complete=complete))
    chunks = TABLES[CHUNKS]
    before = connection.execute(chunks.select()).all()
    with pytest.raises(DBAPIError, match="already finalized"), connection.begin_nested():
        put(connection, CHUNKS, **stream_values(CHUNKS, 1))
    assert connection.execute(chunks.select()).all() == before


@pytest.mark.parametrize("first,second", STREAM_PAIRS)
@pytest.mark.parametrize("mismatch", ["plugin_id", "channel"])
def test_stream_ownership(plugin_database, first, second, mismatch):
    with plugin_database.begin() as connection:
        check_stream_ownership(connection, first, second, mismatch)


@pytest.mark.parametrize("complete", [False, True])
def test_terminal_stream_receipt_refuses_late_chunks(plugin_database, complete):
    with plugin_database.begin() as connection:
        check_final_receipt(connection, complete)


@pytest.mark.parametrize("table", IMMUTABLE)
def test_append_only_update_and_delete(plugin_database, table):
    target = TABLES[table]
    pk = next(iter(target.primary_key.columns))
    with plugin_database.begin() as connection:
        seed(connection, operation=True)
        put(connection, table, **evidence(table))
        before = connection.execute(target.select()).all()
        for operation in (target.update().values({pk: pk}), target.delete()):
            with (
                pytest.raises(IntegrityError, match="keeps every record"),
                connection.begin_nested(),
            ):
                connection.execute(operation)
        assert connection.execute(target.select()).all() == before


@pytest.mark.parametrize("table", IMMUTABLE)
@pytest.mark.parametrize("syntax", ["INSERT OR REPLACE", "REPLACE"])
@pytest.mark.parametrize("identity", ["primary", "rowid", "_rowid_", "oid"])
def test_sqlite_replacement_keeps_every_evidence_row(plugin_database, table, syntax, identity):
    target = TABLES[table]
    columns = [f'"{column.name}"' for column in target.columns]
    timestamp = next(
        column.name for column in target.columns if column.type.python_type is datetime
    )
    select_list = [
        "'2000-01-01'" if column.name == timestamp else name
        for column, name in zip(target.columns, columns, strict=True)
    ]
    if identity != "primary":
        # Change all declared keys, so only the physical row ID can cause the conflict.
        keys = {
            PAYLOADS: {"id", "body_sha256"},
            CHUNKS: {"stream_id"},
            "plugin_records": {"id", "source_key"},
            "plugin_legacy_archives": {"id", "legacy_pk", "canonical_record_id", "source_key"},
        }.get(table, {column.name for column in target.primary_key} - {"plugin_id"})
        for key in keys:
            select_list[columns.index(f'"{key}"')] = f"\"{key}\" || '-replacement'"
        columns.insert(0, identity)
        select_list.insert(0, identity)
    with plugin_database.begin() as connection:
        seed(connection, operation=True)
        put(connection, table, **evidence(table))
        before = connection.execute(target.select()).all()
        guarded = identity == "primary" and table in REPLACEMENT_GUARDED
        message = f"{table} keeps every record: conflicting insert refused"
        with (
            pytest.raises(
                IntegrityError, match=re.escape(message) if guarded else "DELETE refused"
            ) as refused,
            connection.begin_nested(),
        ):
            connection.exec_driver_sql(
                f"{syntax} INTO {table} ({','.join(columns)}) "
                f"SELECT {','.join(select_list)} FROM {table}"
            )
        if guarded:
            assert str(refused.value.orig) == message
        assert connection.execute(target.select()).all() == before


@pytest.mark.parametrize(
    "table,first,replace",
    [
        ("plugin_records", {}, {"source_key": "first"}),
        (PAYLOADS, {}, {}),
        (PAYLOADS, {"stream_id": "stream"}, {"stream_id": "stream"}),
        ("plugin_legacy_archives", {}, {"canonical_record_id": "first"}),
        ("plugin_legacy_archives", {}, {"legacy_pk": "first"}),
        ("plugin_legacy_archives", {}, {"source_key": "first"}),
    ],
)
def test_sqlite_alternate_key_replacement_preserves_bytes(plugin_database, table, first, replace):
    target = TABLES[table]
    with plugin_database.begin() as connection:
        seed(connection)
        put(connection, table, **(evidence(table) | first))
        before = connection.execute(target.select()).all()
        with pytest.raises(IntegrityError, match="DELETE refused"), connection.begin_nested():
            connection.execute(
                target.insert()
                .prefix_with("OR REPLACE")
                .values(**(evidence(table, "other") | replace))
            )
        assert connection.execute(target.select()).all() == before


@pytest.mark.parametrize(
    "table,columns,values",
    [
        (
            "plugin_audit",
            "id,actor_category,action,result,changed_keys",
            "?,'local','install','success','[]'",
        ),
        (
            PAYLOADS,
            "id,plugin_id,channel,source,media_type,headers,body_sha256,body_size,complete",
            "?,'example.daily','daily','file','text/plain','{}','digest',0,0",
        ),
    ],
)
def test_negative_rowid_is_valid_and_does_not_disable_guard(
    plugin_database, table, columns, values
):
    with plugin_database.begin() as connection:
        seed(connection)
        row = f"INTO {table} (rowid,{columns}) VALUES (-1,{values})"
        connection.exec_driver_sql(f"INSERT {row}", ("original",))
        connection.exec_driver_sql(
            f"INSERT INTO {table} ({columns}) VALUES ({values})", ("second",)
        )
        select_rows = f"SELECT * FROM {table} ORDER BY rowid"
        before = connection.exec_driver_sql(select_rows).all()
        with pytest.raises(IntegrityError, match="DELETE refused"), connection.begin_nested():
            connection.exec_driver_sql(f"REPLACE {row}", ("replacement",))
        assert connection.exec_driver_sql(select_rows).all() == before


@pytest.mark.parametrize(
    "model,field,limit",
    [
        (plugins.InstalledPlugin, "registry_identity", 1024),
        (plugins.PluginCatalogSnapshot, "registry_identity", 1024),
        (plugins.PluginVersion, "repository", 512),
    ],
)
def test_identity_storage_has_model_and_database_limits(plugin_database, model, field, limit):
    assert getattr(model(**{field: "x" * limit}), field) == "x" * limit
    with pytest.raises(ValueError, match="exceeds storage limit"):
        model(**{field: "x" * (limit + 1)})
    table = model.__tablename__
    with plugin_database.begin() as connection:
        seed(connection)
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
        reject(connection, table, values | {field: "x" * (limit + 1)})
        put(connection, table, **(values | {field: "x" * limit}))
        assert "x" * limit in connection.scalars(select(TABLES[table].c[field])).all()


def check_release_storage_boundary(connection: Connection) -> None:
    seed(connection)
    table = TABLES["plugin_versions"]
    version = LONGEST_RELEASE_VERSION
    tag = f"v{version}"
    values = evidence(table.name) | {"version": version, "tag": tag}
    for field in ("version", "tag"):
        with (
            pytest.raises((DataError, IntegrityError), match="value too long|constraint failed"),
            connection.begin_nested(),
        ):
            put(connection, table.name, **(values | {field: values[field] + "a"}))
    put(connection, table.name, **values)
    assert connection.execute(select(table.c.version, table.c.tag)).one() == (version, tag)


def test_release_storage_boundary(plugin_database):
    with plugin_database.begin() as connection:
        check_release_storage_boundary(connection)


def test_release_version_boundary_matches_manifest_and_registry():
    examples = Path("docs/plugins/examples")
    manifest = json.loads((examples / "manifest.json").read_bytes())
    index = json.loads((examples / "registry-index.json").read_bytes())
    entry = index["plugins"][0]
    release = entry["releases"][0]
    version = LONGEST_RELEASE_VERSION
    tag = f"v{version}"
    release.update(version=version, tag=tag)
    entry["security_status"][0]["replacement_version"] = version
    manifest["version"] = version
    assert validate_index(index)["plugins"][0]["releases"][0]["tag"] == tag
    assert validate_manifest(manifest, release=release, packages={})["version"] == version

    for extra in ("a", "aa"):
        with pytest.raises(PluginValidationError, match="schema_string_length"):
            validate_manifest(manifest | {"version": version + extra}, packages={})
    release["version"] = version + "a"
    with pytest.raises(PluginValidationError, match="schema_string_length"):
        validate_index(index)
    release.update(version=version, tag=tag + "a")
    with pytest.raises(PluginValidationError, match="schema_string_length"):
        validate_index(index)
