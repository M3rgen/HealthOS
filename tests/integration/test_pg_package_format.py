"""Check which lexical bytes a typed PostgreSQL JSON text bind can restore."""

import pytest
from sqlalchemy import JSON, Text, bindparam, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB

from app.services.archive.package import encode

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("sql_type,wire_type", [(JSON, "json"), (JSONB, "jsonb")])
async def test_pg_json_text_bind_round_trip(pg_sessions, sql_type, wire_type):
    original = '{"z":-0,"a":1.230000000000000000001e+02}'
    expression = cast(bindparam("doc", type_=Text()), sql_type)
    statement = select(cast(expression, Text), func.pg_typeof(expression).cast(Text))
    column = encode.ColumnSchema("doc", wire_type, True)
    async with pg_sessions() as session:
        stored, kind = (await session.execute(statement, {"doc": original})).one()
        assert kind == wire_type
        value = encode.decode_scalar(column, encode.JsonText(stored.encode()))
        rebound, _ = (await session.execute(statement, {"doc": value.data.decode()})).one()
        assert stored == rebound
        if wire_type == "json":
            assert stored == original
        else:
            assert stored == '{"a": 123.0000000000000000001, "z": 0}'
        for original_null, expected in ((None, None), ("null", "null")):
            row = (await session.execute(statement, {"doc": original_null})).one()
            assert row[0] == expected
