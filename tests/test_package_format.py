"""Byte-exact v1 vectors for the writer and the independent verifier."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import (
    JSON,
    Column,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    bindparam,
    cast,
    create_engine,
    select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from app.core.normalization import payload_hash
from app.db.base import Base
from app.services.archive.package import catalog, encode

C = encode.ColumnSchema
VECTOR = (
    r'{"$sql_null":["sql"],"date":"1960-01-02","decimal":"0.0000","document":'
    r'{"z":9.123456789012345678900,"a":[1e+02,-0,1.00],"s":"a \" \\ ü","q":"\u00fc"},'
    r'"empty":"","false":false,"float":-0.0,"id":"00000000-0000-0000-0000-000000000007",'
    r'"literal":null,"nan":"NaN","neg":"-Infinity","ordinary":null,"pos":"Infinity","sql":null,'
    r'"text":"Ö\n\t\"\\","timestamp":"2101-07-08T09:10:11.000012+00:00","zero":0,'
    r'"zone":"Europe/Brussels"}'
).encode()


def _fields():
    return (
        (C("zone", "text", False), "Europe/Brussels"),
        (
            C("timestamp", "timestamp", False),
            datetime(2101, 7, 8, 11, 10, 11, 12, timezone(timedelta(hours=2))),
        ),
        (C("id", "uuid", False, 1), UUID(int=7)),
        (C("date", "date", False), date(1960, 1, 2)),
        (
            C("document", "jsonb", False),
            encode.JsonText(
                r' { "z":9.123456789012345678900, "a": [1e+02, -0, 1.00], '
                r'"s":"a \" \\ ü", "q" : "\u00fc"} '.encode()
            ),
        ),
        (C("literal", "json", True), encode.JsonText(b"null")),
        (C("sql", "jsonb", True), None),
        (C("ordinary", "text", True), None),
        (C("empty", "text", False), ""),
        (C("decimal", "decimal", False, scale=4), Decimal("0")),
        (C("float", "float", False), -0.0),
        (C("false", "boolean", False), False),
        (C("zero", "integer", False), 0),
        (C("nan", "float", False), float("nan")),
        (C("neg", "float", False), float("-inf")),
        (C("pos", "float", False), float("inf")),
        (C("text", "text", False), 'Ö\n\t"\\'),
    )


async def _encoded(fields):
    row = encode.encode_row(
        tuple(column for column, _ in fields), {column.name: value for column, value in fields}
    )
    fragments = [piece async for piece in row.chunks()]
    wire = b"".join(wire for wire, _ in fragments)
    logical = b"".join(wire if logical is None else logical for wire, logical in fragments)
    assert await row.size_with_lf() == len(wire) + 1
    return wire, logical


async def test_wire_encoding_vectors(monkeypatch):
    fields = _fields()
    assert await _encoded(fields) == (VECTOR, VECTOR)
    assert await _encoded(tuple(reversed(fields))) == (VECTOR, VECTOR)

    # Split the UTF-8 code points, quotes and escapes at every possible byte boundary.
    monkeypatch.setattr(encode, "_TEXT_BLOCK", 1)

    def streamed(value):
        data = value.data if isinstance(value, encode.JsonText) else value.encode()

        async def read(offset, length):
            assert length == 1
            return data[offset : offset + length]

        return encode.ByteSource(len(data), read)

    wide = tuple(
        (column, streamed(value) if column.name in {"document", "text"} else value)
        for column, value in fields
    )
    assert await _encoded(wide) == (VECTOR, VECTOR)
    decoded = json.loads(VECTOR)
    assert decoded["decimal"] == "0.0000"
    assert decoded["zero"] == 0 and decoded["false"] is False
    assert decoded["ordinary"] is decoded["literal"] is decoded["sql"] is None
    assert decoded["$sql_null"] == ["sql"]
    assert decoded["timestamp"].endswith(".000012+00:00")

    columns = {column.name: column for column, _ in fields}
    assert encode.decode_scalar(columns["id"], decoded["id"]) == UUID(int=7)
    assert encode.decode_scalar(columns["date"], decoded["date"]) == date(1960, 1, 2)
    assert encode.decode_scalar(columns["timestamp"], decoded["timestamp"]) == datetime(
        2101, 7, 8, 9, 10, 11, 12, UTC
    )
    assert encode.decode_scalar(columns["decimal"], decoded["decimal"]).as_tuple().exponent == -4
    assert encode.decode_scalar(columns["empty"], "NaN") == "NaN"
    assert encode.decode_scalar(columns["pos"], "Infinity") == float("inf")
    literal = encode.JsonText(b"null")
    assert encode.decode_scalar(columns["literal"], literal) == literal
    assert encode.decode_scalar(columns["sql"], None, sql_null=True) is None

    # Stored SQL tokens deliberately differ from the Google record digest representation.
    doc = next(value for column, value in fields if column.name == "document")
    assert (
        payload_hash(json.loads(doc.data))
        == hashlib.sha256(
            '{"a":[100.0,0,1.0],"q":"ü","s":"a \\" \\\\ ü","z":9.123456789012346}'.encode()
        ).hexdigest()
    )
    assert hashlib.sha256(doc.data).hexdigest() != payload_hash(json.loads(doc.data))


def test_schema_keeps_storage_kind_primary_key_and_composite_foreign_key_order():
    metadata = MetaData()
    Table(
        "parent",
        metadata,
        Column("z", Integer, primary_key=True),
        Column("a", Integer, primary_key=True),
    )
    child = Table(
        "child",
        metadata,
        Column("right_id", Integer, primary_key=True),
        Column("left_id", Integer, primary_key=True),
        Column("score", Numeric(8, 4), nullable=False),
        Column("doc", JSON().with_variant(JSONB(), "postgresql")),
        ForeignKeyConstraint(("left_id", "right_id"), ("parent.z", "parent.a")),
    )
    with create_engine("sqlite://").connect() as conn:
        test_schema = encode.table_schema(child, catalog.TableClass.RAW, conn.dialect)
    pg_schema = encode.table_schema(child, catalog.TableClass.RAW, postgresql.dialect())
    assert pg_schema.columns == (
        C("right_id", "integer", False, 1),
        C("left_id", "integer", False, 2),
        C("score", "decimal", False, scale=4, precision=8),
        C("doc", "jsonb", True),
    )
    assert test_schema.columns[-1] == C("doc", "json", True)
    assert pg_schema.foreign_keys == (
        encode.ForeignKey(("left_id", "right_id"), "parent", ("z", "a")),
    )
    for table in Base.metadata.tables.values():
        if catalog.row_columns(table.name):
            spec = catalog.TABLE_CATALOG[table.name]
            schema = encode.table_schema(table, spec.category, postgresql.dialect())
            assert tuple(c.name for c in schema.columns) == catalog.row_columns(table.name)
    garmin = encode.table_schema(
        Base.metadata.tables["garmin_api_responses"], catalog.TableClass.RAW, postgresql.dialect()
    )
    fields = {column.name: column for column in garmin.columns}
    assert fields["body"].type == "bytes" and fields["body"].nullable
    assert fields["headers"].type == "json" and fields["headers"].nullable
    assert all(
        not fields[key].nullable
        for key in ("id", "fetched_at", "status_code", "body_size", "body_sha256")
    )


async def test_json_text_bind_round_trip_on_test_engine():
    metadata = MetaData()
    table = Table("fixture", metadata, Column("doc", JSON))
    with create_engine("sqlite://").begin() as conn:
        metadata.create_all(conn)
        statement = table.insert().values(doc=bindparam("doc", type_=Text()))
        original = encode.JsonText(b'{"z":-0,"a":1.230000000000000000001e+02}')
        column = encode.table_schema(table, catalog.TableClass.RAW, conn.dialect).columns[0]
        for doc in (original, encode.JsonText(b"null")):
            bound = encode.decode_scalar(column, doc)
            conn.execute(statement, {"doc": bound.data.decode()})
        conn.execute(statement, {"doc": None})
        assert list(conn.scalars(select(cast(table.c.doc, Text)))) == [
            original.data.decode(),
            "null",
            None,
        ]


@pytest.mark.parametrize(
    "column,value",
    [
        (C("invalid", "json", True), {"decoded": "would lose tokens"}),
        (C("invalid", "text", False), None),
        (C("invalid", "decimal", False, scale=2), Decimal("1.234")),
        (C("invalid", "timestamp", True), datetime(2026, 1, 1)),
    ],
)
async def test_encoding_refuses_lossy_values(column, value):
    with pytest.raises(ValueError):
        await _encoded(((column, value),))


async def test_content_digest_independent_of_order_and_segments(monkeypatch):
    from test_package_writer import export_synthetic, table_stream

    def rows(records):
        return table_stream("sample", records, with_bodies=True)

    original = [(3, b"abc"), (1, b""), (2, None)]
    first, _ = await export_synthetic((rows(original),))
    monkeypatch.setattr("app.services.archive.package.writer._SEGMENT_BYTES", 2)
    monkeypatch.setattr("app.services.archive.package.writer._LINE_BYTES", 128)
    second, _ = await export_synthetic((rows(list(reversed(original))),))
    repeated, _ = await export_synthetic((rows([*original, (4, b"abc")]),))
    changed, _ = await export_synthetic((rows([(3, b"abd"), *original[1:]]),))
    [entry], [reordered] = first["tables"], second["tables"]
    assert entry["members"] != reordered["members"]
    assert entry["rows"] == reordered["rows"] == 3
    assert entry["content_digest"] == reordered["content_digest"]
    assert repeated["tables"][0]["rows"] == 4
    assert entry["content_digest"] != repeated["tables"][0]["content_digest"]
    assert entry["content_digest"] != changed["tables"][0]["content_digest"]

    abc = hashlib.sha256(b"abc").hexdigest()
    empty = hashlib.sha256(b"").hexdigest()
    logical = [
        f'{{"body":{{"$bytes":{{"sha256":"{abc}","size":3}}}},"id":3}}',
        f'{{"body":{{"$bytes":{{"sha256":"{empty}","size":0}}}},"id":1}}',
        '{"body":null,"id":2}',
    ]
    total = sum(int(hashlib.sha256(row.encode()).hexdigest(), 16) for row in logical) % (1 << 256)
    assert entry["content_digest"] == f"{total:064x}"
    same_row = int(hashlib.sha256(b'{"id":7}').hexdigest(), 16)
    duplicate, _ = await export_synthetic((table_stream("sample", [7, 7]),))
    assert duplicate["tables"][0]["rows"] == 2
    assert duplicate["tables"][0]["content_digest"] == f"{2 * same_row % (1 << 256):064x}"
