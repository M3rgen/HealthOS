"""Native PostgreSQL signatures of the four a001 relations and their archive guards."""

import sqlalchemy as sa
from sqlalchemy.schema import ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

from migrations.apple_core_schema import GUARDED, TABLES

_RELATION = """
    SELECT c.relkind::text, c.relpersistence::text, c.relispartition, c.relrowsecurity,
           c.relforcerowsecurity, c.relreplident::text, NOT EXISTS (
               SELECT 1 FROM pg_inherits AS inherited
               WHERE inherited.inhparent = c.oid OR inherited.inhrelid = c.oid
           ), NOT EXISTS (SELECT 1 FROM pg_rewrite AS r WHERE r.ev_class = c.oid)
    FROM pg_class AS c WHERE c.oid = :relation
"""

_COLUMNS = """
    SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
           CASE WHEN def.oid IS NULL THEN NULL
                WHEN sequence.oid IS NOT NULL
                AND sequence_name.nspname = 'public'
                AND sequence.relname = owner.relname || '_id_seq'
                AND sequence.relpersistence = 'p'
                AND seq.seqtypid = 'bigint'::regtype AND seq.seqstart = 1
                AND seq.seqmin = 1 AND seq.seqmax = 9223372036854775807
                AND seq.seqincrement = 1 AND seq.seqcache = 1 AND NOT seq.seqcycle
                AND pg_get_expr(def.adbin, def.adrelid) =
                    'nextval(' || quote_literal(sequence.oid::regclass::text) || '::regclass)'
                THEN 'owned serial' ELSE pg_get_expr(def.adbin, def.adrelid) END,
           a.attidentity::text, a.attgenerated::text, a.attcollation = typ.typcollation
    FROM pg_attribute AS a
    JOIN pg_type AS typ ON typ.oid = a.atttypid
    JOIN pg_class AS owner ON owner.oid = a.attrelid
    LEFT JOIN pg_attrdef AS def ON def.adrelid = a.attrelid AND def.adnum = a.attnum
    LEFT JOIN pg_class AS sequence ON sequence.oid = to_regclass(
        pg_get_serial_sequence(a.attrelid::regclass::text, a.attname)
    )
    LEFT JOIN pg_namespace AS sequence_name ON sequence_name.oid = sequence.relnamespace
    LEFT JOIN pg_sequence AS seq ON seq.seqrelid = sequence.oid
    WHERE a.attrelid = :relation AND a.attnum > 0 AND NOT a.attisdropped
    ORDER BY a.attnum
"""

_CONSTRAINTS = """
    SELECT co.conname, co.contype::text,
           ARRAY(SELECT a.attname::text FROM unnest(co.conkey) WITH ORDINALITY AS k(num, pos)
                 JOIN pg_attribute AS a ON a.attrelid = co.conrelid AND a.attnum = k.num
                 ORDER BY k.pos),
           n.nspname, c.relname,
           ARRAY(SELECT a.attname::text FROM unnest(co.confkey) WITH ORDINALITY AS k(num, pos)
                 JOIN pg_attribute AS a ON a.attrelid = co.confrelid AND a.attnum = k.num
                 ORDER BY k.pos),
           co.convalidated AND NOT co.condeferrable AND NOT co.condeferred AND
           (co.contype != 'f' OR
            (co.confupdtype = 'a' AND co.confdeltype = 'a' AND co.confmatchtype = 's'))
    FROM pg_constraint AS co
    LEFT JOIN pg_class AS c ON c.oid = co.confrelid
    LEFT JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE co.conrelid = :relation AND co.contype != 'n'
"""

_INDEXES = """
    SELECT c.relname, i.indisunique, i.indisprimary,
           ARRAY(SELECT a.attname::text
                 FROM unnest(i.indkey::smallint[]) WITH ORDINALITY AS k(num, pos)
                 JOIN pg_attribute AS a ON a.attrelid = i.indrelid AND a.attnum = k.num
                 ORDER BY k.pos),
           am.amname = 'btree' AND i.indisvalid AND i.indisready AND i.indislive
           AND i.indimmediate AND NOT i.indnullsnotdistinct
           AND i.indnatts = i.indnkeyatts AND i.indexprs IS NULL AND i.indpred IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM generate_series(0, i.indnkeyatts - 1) AS key(pos)
               LEFT JOIN pg_attribute AS a ON a.attrelid = i.indrelid
                   AND a.attnum = i.indkey[key.pos]
               LEFT JOIN pg_opclass AS opclass ON opclass.oid = i.indclass[key.pos]
               WHERE i.indoption[key.pos] != 0 OR i.indcollation[key.pos] != a.attcollation
                   OR NOT opclass.opcdefault
           )
    FROM pg_index AS i
    JOIN pg_class AS c ON c.oid = i.indexrelid
    JOIN pg_am AS am ON am.oid = c.relam
    WHERE i.indrelid = :relation
"""

_TRIGGERS = """
    SELECT t.tgname, t.tgtype, t.tgenabled::text,
           t.tgfoid = to_regprocedure('public.healthos_refuse_change()')
           AND t.tgqual IS NULL AND t.tgnargs = 0 AND cardinality(t.tgattr::smallint[]) = 0
           AND t.tgconstraint = 0 AND t.tgparentid = 0
           AND t.tgoldtable IS NULL AND t.tgnewtable IS NULL
    FROM pg_trigger AS t WHERE t.tgrelid = :relation AND NOT t.tgisinternal
"""

_FK_GUARDS = """
    SELECT t.tgname FROM pg_trigger AS t
    JOIN pg_constraint AS co ON co.oid = t.tgconstraint
    WHERE (co.conrelid = :relation OR co.confrelid = :relation)
          AND co.contype = 'f' AND t.tgisinternal AND t.tgenabled != 'O'
"""

_REFUSE_BODY = """
BEGIN
    RAISE EXCEPTION USING MESSAGE =
        TG_TABLE_NAME || ' keeps every record: ' || TG_OP || ' refused';
END
"""


def validate_guard_function(bind: sa.Connection) -> None:
    # 0011 owns the function. Check its stored body and behavior-affecting attributes.
    function = bind.execute(
        sa.text("""
            SELECT p.prosrc, l.lanname = 'plpgsql' AND p.prorettype = 'trigger'::regtype
                AND NOT p.prosecdef AND NOT p.proisstrict AND p.proconfig IS NULL
            FROM pg_proc AS p JOIN pg_language AS l ON l.oid = p.prolang
            WHERE p.oid = to_regprocedure('public.healthos_refuse_change()')
        """)
    ).one_or_none()
    if function is None or not function[1] or function[0].strip() != _REFUSE_BODY.strip():
        raise RuntimeError("Apple archive guard function healthos_refuse_change() differs")


def _objects(bind: sa.Connection, query: str, relation: int) -> dict:
    return {
        name: tuple(values)
        for name, *values in bind.execute(sa.text(query), {"relation": relation})
    }


def _compare(table: str, kind: str, expected: dict, actual: dict) -> None:
    if missing := expected.keys() - actual.keys():
        raise RuntimeError(f"Apple archive {table} is missing {kind}: {', '.join(sorted(missing))}")
    if extra := actual.keys() - expected.keys():
        raise RuntimeError(
            f"Apple archive {table} has unexpected {kind}: {', '.join(sorted(extra))}"
        )
    for name, properties in expected.items():
        if actual[name] != properties:
            raise RuntimeError(f"Apple archive {table} {kind} {name} definition differs")


def _expected_columns(bind: sa.Connection, table: sa.Table) -> dict:
    columns = {}
    for column in table.c:
        native_type = column.type.compile(dialect=bind.dialect).lower()
        native_type = native_type.replace("varchar(", "character varying(")
        default = None
        if column.autoincrement is True:
            default = "owned serial"
        elif column.server_default is not None:
            default = str(column.server_default.arg.compile(dialect=bind.dialect))
        columns[column.name] = (native_type, not column.nullable, default, "", "", True)
    return columns


def _expected_keys(table: sa.Table) -> tuple[dict, dict]:
    constraints = {}
    indexes = {
        index.name: (False, False, list(index.columns.keys()), True) for index in table.indexes
    }
    for constraint in sorted(table.constraints, key=lambda constraint: constraint.name):
        columns = list(constraint.columns.keys())
        if isinstance(constraint, ForeignKeyConstraint):
            target = constraint.elements[0].column
            signature = ("f", columns, "public", target.table.name, [target.name], True)
        else:
            assert isinstance(constraint, PrimaryKeyConstraint | UniqueConstraint)
            primary = isinstance(constraint, PrimaryKeyConstraint)
            signature = ("p" if primary else "u", columns, None, None, [], True)
            indexes[constraint.name] = (True, primary, columns, True)
        constraints[constraint.name] = signature
    return constraints, indexes


def _validate_table(bind: sa.Connection, table: sa.Table) -> None:
    name = table.name
    relation = bind.scalar(sa.text("SELECT to_regclass(:name)::oid"), {"name": f"public.{name}"})
    shape = bind.execute(sa.text(_RELATION), {"relation": relation}).one_or_none()
    if shape != ("r", "p", False, False, False, "d", True, True):
        raise RuntimeError(f"Apple archive table {name} relation properties differ")
    columns = _objects(bind, _COLUMNS, relation)
    _compare(name, "columns", _expected_columns(bind, table), columns)
    if list(columns) != list(table.c.keys()):
        raise RuntimeError(f"Apple archive {name} column order differs")
    constraints, indexes = _expected_keys(table)
    _compare(name, "constraints", constraints, _objects(bind, _CONSTRAINTS, relation))
    _compare(name, "indexes", indexes, _objects(bind, _INDEXES, relation))
    # tgtype bits from PostgreSQL's trigger catalog: 1 ROW, 2 BEFORE, 8 DELETE,
    # 16 UPDATE, 32 TRUNCATE. a001 has no WHEN, transition table or UPDATE OF list.
    triggers = {}
    if name in GUARDED:
        triggers = {f"{name}_append_only": (27, "A", True), f"{name}_no_truncate": (34, "A", True)}
    _compare(name, "triggers", triggers, _objects(bind, _TRIGGERS, relation))
    if bind.execute(sa.text(_FK_GUARDS), {"relation": relation}).first() is not None:
        raise RuntimeError(f"Apple archive {name} foreign key trigger mode differs")


def validate_postgresql(bind: sa.Connection) -> None:
    validate_guard_function(bind)
    for table in TABLES:
        _validate_table(bind, table)
