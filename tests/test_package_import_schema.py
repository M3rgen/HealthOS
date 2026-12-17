"""Receipt schema, historical admission and isolated v1 verification."""

import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from support.migration_chain import PACKAGE_IMPORT_MIGRATION
from test_package_verify import failure, package, project, rewrite, sha
from test_package_verify_export import run_cli

from app.core.config import get_settings
from app.db.base import Base
from app.services.archive.package import encode
from scripts import verify_package as verifier

PARENT = "20261208_0060_no_replace"
# The receipt revision. Later revisions (support.migration_chain.HEAD) may follow it.
HEAD = "20261208_0061_package_imports"
FIRST = "20261203_0055_apple_packages"
TABLE = "package_imports"
WHEN = datetime(2092, 1, 2, 12, 3, 4, 567890, tzinfo=UTC)
COLUMNS = (
    "id",
    "imported_at",
    "manifest_sha256",
    "format_version",
    "source_app_version",
    "source_alembic_heads",
    "table_counts",
    "result",
)
VALUES = (
    sha(b"synthetic manifest"),
    1,
    "0+unknown",
    json.dumps([FIRST]),
    '{"raw_api_responses":0}',
    "passed",
)
INSERT = (
    "INSERT INTO package_imports (manifest_sha256, format_version, source_app_version, "
    "source_alembic_heads, table_counts, result) VALUES (?, ?, ?, ?, ?, ?)"
)
SOURCE_VERSION_CHECK = "ck_package_imports_source_app_version_chars"
SOURCE_VERSION_CASES = (
    ("0.3.0.1", True),
    ("1.0+local", True),
    ("0+unknown", True),
    ("2!1.0_a-b", True),
    ("V1.0RC1", True),
    ("1.0 beta", False),
    ("http://x", False),
    ("a/b", False),
    ("a\\b", False),
    ("1.0\n", False),
    ("1.0\t", False),
    ("\uff11.0", False),
    ("é1", False),
    ("1.0;x", False),
    ("1.0*", False),
    ("1.0[", False),
    ("1.0]", False),
    ("1.0?", False),
)
SQLITE_GUARDS = {
    "package_imports_no_update",
    "package_imports_no_delete",
    "package_imports_no_replace",
}
DOWNGRADE_REFUSAL = (
    r"\Apackage_imports holds rows; downgrade refused / Makbuzlar varken göç geri alınamaz\Z"
)


@pytest.fixture
def receipt_database(tmp_path, monkeypatch):
    path = tmp_path / "receipt.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    try:
        yield path, Config("alembic.ini")
    finally:
        get_settings.cache_clear()


def _sqlite_schema(connection):
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()


def _sqlite_snapshot(connection):
    return (
        _sqlite_schema(connection),
        connection.execute("SELECT * FROM alembic_version").fetchall(),
        connection.execute("SELECT * FROM package_imports ORDER BY id").fetchall(),
    )


def _assert_sqlite_receipt_shape(connection):
    columns = connection.execute("PRAGMA table_info(package_imports)").fetchall()
    assert [row[1] for row in columns] == list(COLUMNS)
    assert [row[2] for row in columns] == [
        "INTEGER",
        "DATETIME",
        "VARCHAR(64)",
        "INTEGER",
        "VARCHAR(128)",
        "JSON",
        "JSON",
        "VARCHAR(16)",
    ]
    assert [row[3] for row in columns] == [1] * 8
    assert [row[5] for row in columns] == [1, *([0] * 7)]
    assert columns[1][4] == "CURRENT_TIMESTAMP"
    assert columns[-1][4] is None
    assert connection.execute("PRAGMA foreign_key_list(package_imports)").fetchall() == []
    assert connection.execute("PRAGMA index_list(package_imports)").fetchall() == []
    shape = [row for row in _sqlite_schema(connection) if row[2] == TABLE]
    assert {row[1] for row in shape} == {TABLE, *SQLITE_GUARDS}


@pytest.mark.parametrize("model", [False, True], ids=["alembic", "metadata"])
def test_receipt_no_updates_or_nonempty_downgrade(receipt_database, model):
    path, config = receipt_database
    if model:
        engine = create_engine(f"sqlite:///{path}")
        Base.metadata.create_all(engine)
        engine.dispose()
    else:
        command.upgrade(config, HEAD)

    # An independent connection has no app listener and no recursive trigger setting.
    with sqlite3.connect(path) as connection:
        _assert_sqlite_receipt_shape(connection)
        assert connection.execute("PRAGMA recursive_triggers").fetchone() == (0,)
        _assert_sqlite_invalid_receipts(connection)
        generated = connection.execute(INSERT, VALUES).lastrowid
        historical_insert = INSERT.replace(
            "(manifest_sha256", "(id, imported_at, manifest_sha256"
        ).replace("VALUES (", "VALUES (?, ?, ")
        historical = (701, WHEN.isoformat(), *VALUES)
        connection.execute(historical_insert, historical)
        assert generated is not None and 0 < generated < historical[0]
        for sql, args in (
            ("UPDATE package_imports SET id = id", ()),
            ("DELETE FROM package_imports", ()),
            (historical_insert.replace("INSERT", "INSERT OR REPLACE"), historical),
            (
                historical_insert + " ON CONFLICT(id) DO UPDATE SET result=excluded.result",
                historical,
            ),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="package_imports keeps every record"):
                connection.execute(sql, args)
        if not model:
            before = _sqlite_snapshot(connection)
    if not model:
        with pytest.raises(RuntimeError, match=DOWNGRADE_REFUSAL):
            command.downgrade(config, PARENT)
        with sqlite3.connect(path) as connection:
            assert _sqlite_snapshot(connection) == before
        command.upgrade(config, "head")


def _assert_sqlite_invalid_receipts(connection):
    insert_with_id = INSERT.replace("(manifest_sha256", "(id, manifest_sha256").replace(
        "VALUES (", "VALUES (?, "
    )
    for receipt_id in (0, -1):
        with pytest.raises(sqlite3.IntegrityError, match="ck_package_imports_id"):
            connection.execute(insert_with_id, (receipt_id, *VALUES))
    for column, value in (
        (0, "a" * 63),
        (0, "A" * 64),
        (0, "a" * 63 + "é"),
        (0, "a" * 64 + "\x00"),
        (0, b"a" * 64),
        (0, "g" * 64),
        (1, 0),
        (1, 1.5),
        (1, "invalid"),
        (2, ""),
        (2, "v" * 129),
        (2, "1.0\x00"),
        (3, "null"),
        (3, "{}"),
        (3, "invalid"),
        (4, "null"),
        (4, "[]"),
        (4, "invalid"),
        (5, "pending"),
        (5, None),
    ):
        bad = list(VALUES)
        bad[column] = value
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(INSERT, bad)


@pytest.mark.parametrize("model", [False, True], ids=["alembic", "metadata"])
@pytest.mark.parametrize(("version", "stored"), SOURCE_VERSION_CASES)
def test_receipt_source_version_characters(receipt_database, model, version, stored):
    path, config = receipt_database
    if model:
        engine = create_engine(f"sqlite:///{path}")
        try:
            Base.metadata.create_all(engine)
        finally:
            engine.dispose()
    else:
        command.upgrade(config, "head")

    values = (*VALUES[:2], version, *VALUES[3:])
    with sqlite3.connect(path) as connection:
        if stored:
            row = connection.execute(INSERT + " RETURNING source_app_version", values).fetchone()
            assert row == (version,)
        else:
            with pytest.raises(sqlite3.IntegrityError, match=rf"\b{SOURCE_VERSION_CHECK}\Z"):
                connection.execute(INSERT, values)


def test_empty_receipt_downgrade_holds_writer_reservation(receipt_database):
    path, config = receipt_database
    command.upgrade(config, PARENT)
    with sqlite3.connect(path) as writer:
        before = _sqlite_schema(writer)
        command.upgrade(config, HEAD)
        upgrade = _sqlite_snapshot(writer)
        assert {row[1] for row in set(upgrade[0]) - set(before)} == {TABLE, *SQLITE_GUARDS}
        assert set(before) <= set(upgrade[0])
        assert upgrade[1:] == ([(HEAD,)], [])
        observed = []

        def check_writer(conn, cursor, statement, params, context, many):
            if statement.strip().lower() == "select count(*) from package_imports":
                writer.execute("PRAGMA busy_timeout = 0")
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    writer.execute(INSERT, VALUES)
                writer.rollback()
                observed.append(statement)

        event.listen(Engine, "after_cursor_execute", check_writer)
        try:
            command.downgrade(config, PARENT)
        finally:
            event.remove(Engine, "after_cursor_execute", check_writer)
        assert len(observed) == 1
        assert _sqlite_schema(writer) == before
        assert writer.execute("SELECT * FROM alembic_version").fetchall() == [(PARENT,)]
        command.upgrade(config, HEAD)
        assert _sqlite_snapshot(writer) == upgrade
        command.upgrade(config, "head")


def test_receipt_downgrade_reserves_writes_in_open_transaction(receipt_database):
    path, config = receipt_database
    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with sqlite3.connect(path, timeout=0) as writer:
            writer.execute(INSERT, VALUES)
            writer.commit()
            before = _sqlite_snapshot(writer)
            with engine.begin() as connection:
                connection.exec_driver_sql("BEGIN")
                count = connection.exec_driver_sql("SELECT count(*) FROM package_imports").scalar()
                assert count == 1
                with Operations.context(MigrationContext.configure(connection)):
                    with pytest.raises(RuntimeError, match=DOWNGRADE_REFUSAL):
                        PACKAGE_IMPORT_MIGRATION.downgrade()
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    writer.execute(INSERT, VALUES)
                writer.rollback()
            assert _sqlite_snapshot(writer) == before
    finally:
        engine.dispose()


def test_receipt_downgrade_refuses_offline(receipt_database):
    _, config = receipt_database
    config.output_buffer = StringIO()
    with pytest.raises(RuntimeError, match="online downgrade"):
        command.downgrade(config, f"{HEAD}:{PARENT}", sql=True)
    assert "DROP" not in config.output_buffer.getvalue()


def _image(digest, **changes):
    from app.services.archive.package.receipts import ReceiptImage

    image = ReceiptImage(
        701,
        WHEN,
        digest,
        1,
        "0+unknown",
        (FIRST,),
        encode.JsonText(b'{"raw_api_responses":0}'),
        "passed",
    )
    return replace(image, **changes)


def test_validate_historical_receipt():
    from app.services.archive.package.receipts import RECEIPT_TABLES, validate_receipt

    assert set(RECEIPT_TABLES) == set(verifier.HEADS)
    for index, head in enumerate(verifier.HEADS):
        _, expected = verifier._catalogue(
            index, {"derived": True, "omit_gps_files_and_tracks": False}
        )
        assert RECEIPT_TABLES[head] == expected
    image = _image(VALUES[0])
    validate_receipt(image, RECEIPT_TABLES)
    validate_receipt(
        replace(image, source_app_version="1!2.0RC1.post2.dev3+Mixed_Name"), RECEIPT_TABLES
    )
    for changes in (
        {"id": True},
        {"id": 2**63},
        {"imported_at": WHEN.replace(tzinfo=None)},
        {"imported_at": WHEN.astimezone(timezone(timedelta(hours=2)))},
        {"manifest_sha256": "A" * 64},
        {"format_version": True},
        {"format_version": 1.0},
        {"format_version": 2},
        {"result": "pending"},
        {"source_app_version": " 1.0"},
        {"source_app_version": "1.0 "},
        {"source_app_version": "https://example.invalid/1"},
        {"source_app_version": "１.0"},
        {"source_app_version": "1" * 129},
        {"source_alembic_heads": ()},
        {"source_alembic_heads": (FIRST, HEAD)},
        {"source_alembic_heads": ("future",)},
    ):
        with pytest.raises(ValueError, match=r"receipt / .* makbuz"):
            validate_receipt(replace(image, **changes), RECEIPT_TABLES)
    for counts in (
        b'{"context_journal_entries":0}',
        b'{"package_imports":0}',
        b'{"unreviewed":0}',
        b'{"oauth_tokens":0}',
        b'{"raw_api_responses":0,"raw_api_responses":1}',
        b'{"raw_api_responses":true}',
        b'{"raw_api_responses":"1"}',
        b'{"raw_api_responses":-1}',
        b'{"raw_api_responses":1.5}',
        b'{"raw_api_responses":1.0}',
        b'{"raw_api_responses":{}}',
        b'{"raw_api_responses":[]}',
        b"null",
        b"[]",
        b"bad",
    ):
        with pytest.raises(ValueError, match=r"receipt / .* makbuz"):
            validate_receipt(replace(image, table_counts=encode.JsonText(counts)), RECEIPT_TABLES)


def test_receipt_source_version_check_is_validator_superset(receipt_database):
    from app.services.archive.package.receipts import RECEIPT_TABLES, validate_receipt

    versions = (
        "0+unknown",
        "1!2.0RC1.post2.dev3+Mixed_Name",
        "0.3.0.1",
        "1.0+local",
        "V1.0RC1",
        "1.0-alpha.1",
        "1.0_beta_2",
        "1.0-4",
        "1.0.rev2",
        "1.0.dev1",
        "2!1.0",
        "v1!2.3.4.post5.dev6+abc.def",
    )
    path, config = receipt_database
    command.upgrade(config, "head")
    with sqlite3.connect(path) as connection:
        for version in versions:
            validate_receipt(_image(VALUES[0], source_app_version=version), RECEIPT_TABLES)
            values = (*VALUES[:2], version, *VALUES[3:])
            row = connection.execute(INSERT + " RETURNING source_app_version", values).fetchone()
            assert row == (version,)
    assert set("".join(versions)) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.!+_-"
    )


@pytest.mark.parametrize(
    ("receipt_id", "count", "valid"),
    [
        (0, "0", False),
        (-5, "0", False),
        (2**63, "0", False),
        (1, str(10**30), False),
        (1, "-1", False),
        (1, "0", True),
        (2**63 - 1, str(2**63 - 1), True),
        (1, "-0", True),
    ],
)
def test_validate_receipt_integer_bounds(receipt_id, count, valid):
    from app.services.archive.package.receipts import RECEIPT_TABLES, validate_receipt

    counts = encode.JsonText(f'{{"raw_api_responses":{count}}}'.encode())
    image = _image(VALUES[0], id=receipt_id, table_counts=counts)
    if valid:
        validate_receipt(image, RECEIPT_TABLES)
    else:
        with pytest.raises(ValueError, match=r"receipt / .* makbuz"):
            validate_receipt(image, RECEIPT_TABLES)


async def test_old_manifest_without_receipts_is_supported(tmp_path, capsys):
    old_zip = tmp_path / "historical.zip"
    script = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), script)
    assert verifier.HEADS[5] == PARENT
    for head in verifier.HEADS[:6]:
        digest = await package(old_zip, settings={"head": head})
        with ZipFile(old_zip) as archive:
            assert digest == sha(archive.read("MANIFEST.json"))
            manifest = json.loads(archive.read("MANIFEST.json"))
            assert TABLE not in {table["name"] for table in manifest["tables"]}
        verified = await run_cli(script, old_zip, digest)
        assert verified.returncode == 0, verified.stderr
        assert digest in verified.stdout

    assert HEAD in verifier.HEADS
    from app.services.archive.package.receipts import RECEIPT_TABLES, validate_receipt

    historical = _image(digest, source_alembic_heads=(PARENT,))
    validate_receipt(historical, RECEIPT_TABLES)
    g_zip = tmp_path / "receipt.zip"
    receipt = project(
        TABLE,
        id=historical.id,
        imported_at=historical.imported_at,
        manifest_sha256=historical.manifest_sha256,
        format_version=historical.format_version,
        source_app_version=historical.source_app_version,
        source_alembic_heads=encode.JsonText(json.dumps([PARENT]).encode()),
        table_counts=historical.table_counts,
        result=historical.result,
    )
    for derived in (True, False):
        for omit in (True, False):
            for rows in ([], [receipt]):
                g_digest = await package(
                    g_zip, {TABLE: rows}, settings={"head": HEAD, "derived": derived, "omit": omit}
                )
                _assert_receipt_member(g_zip, rows, historical)
                verified = await run_cli(script, g_zip, g_digest)
                assert verified.returncode == 0, verified.stderr
                assert not verified.stderr and g_digest in verified.stdout
    await _assert_forged_receipt_shapes(g_zip)
    with capsys.disabled():
        print("Copied verifier (-I -S), six pre-G heads and eight G variants")
        print(verified.stdout.strip())


def _assert_receipt_member(path, rows, historical):
    member = "tables/provenance/package_imports/part-0001.jsonl"
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        [table] = [entry for entry in manifest["tables"] if entry["name"] == TABLE]
        assert table["rows"] == len(rows)
        if rows:
            assert table["members"] == [member]
            row = json.loads(archive.read(member))
            assert row["manifest_sha256"] == historical.manifest_sha256
            assert row["table_counts"] == {"raw_api_responses": 0}
            assert row["source_alembic_heads"] == [PARENT]
        else:
            assert table["members"] == []
            assert table["content_digest"] == "0" * 64
            assert member not in archive.namelist()


async def _assert_forged_receipt_shapes(path):
    await package(path, settings={"head": HEAD})
    rewrite(path, lambda _, manifest: manifest["application"].update(alembic_heads=[PARENT]))
    failure(path, "schema")
    await package(path, settings={"head": PARENT})
    rewrite(path, lambda _, manifest: manifest["application"].update(alembic_heads=[HEAD]))
    failure(path, "scope")
    await package(path, settings={"head": HEAD})
    rewrite(path, lambda _, manifest: manifest["application"].update(alembic_heads=["future"]))
    failure(path, "schema")
    await package(path, settings={"head": HEAD})
    rewrite(
        path,
        lambda _, manifest: manifest.update(
            tables=[entry for entry in manifest["tables"] if entry["name"] != TABLE]
        ),
    )
    failure(path, "schema")
    await package(path, settings={"head": HEAD})
    rewrite(
        path,
        lambda _, manifest: next(row for row in manifest["tables"] if row["name"] == TABLE).update(
            content_digest="1" * 64
        ),
    )
    failure(path, "table_digest")
    for field in ("order", "type", "foreign_keys"):
        await package(path, settings={"head": HEAD})
        rewrite(path, lambda entries, _, field=field: _change_schema(entries, field))
        failure(path, "schema")


@pytest.mark.parametrize("excluded", [False, True], ids=["missing", "excluded"])
async def test_receipt_table_is_mandatory(tmp_path, excluded):
    path = tmp_path / "receipt.zip"
    await package(path, settings={"head": HEAD})

    def mutate(entries, manifest):
        if excluded:
            manifest["excluded"].append(
                {"name": TABLE, "class": "provenance", "reason": "synthetic exclusion"}
            )
        else:
            name = "schema/tables.json"
            schema = json.loads(entries[name])
            schema["tables"] = [entry for entry in schema["tables"] if entry["name"] != TABLE]
            entries[name] = encode.compact_json(schema)
            manifest["tables"] = [entry for entry in manifest["tables"] if entry["name"] != TABLE]

    rewrite(path, mutate)
    failure(path, "scope")


def _change_schema(entries, field):
    name = "schema/tables.json"
    schema = json.loads(entries[name])
    [receipt] = [entry for entry in schema["tables"] if entry["name"] == TABLE]
    columns = receipt["columns"]
    if field == "order":
        columns[2], columns[4] = columns[4], columns[2]
    elif field == "type":
        columns[2]["type"] = "integer"
    else:
        receipt["foreign_keys"] = [
            {"columns": ["id"], "table": "raw_api_responses", "referenced_columns": ["id"]}
        ]
    entries[name] = encode.compact_json(schema)
