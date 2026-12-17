"""Raw catalogue fingerprint of one database: the first pass of target inspection.

Coverage is the default. Every base relation of ``pg_catalog`` that initdb created is read
and compared, except the catalogs and columns listed below, each with its reason. A catalog
that a later PostgreSQL version adds is therefore compared without anyone remembering it,
and an object identifier column it adds without a fixed classification refuses.

This pass may assume only the PostgreSQL server binaries and the bootstrap catalogue names
and type output routines it reads (see ``scripts/package_target.py``). It issues no SQL that
could reach anything stored in the inspected database: no view, operator, function call,
cast, ORDER BY, WHERE clause or deparser. Each statement is ``SELECT <columns> FROM
pg_catalog.<catalog>``; it is described before it runs, and runs only if every result column
comes from the expected catalog OID and attribute. Rows arrive one at a time and are charged to
a fixed budget of accepted rows and raw value bytes before they are decoded; the budget limits
what the pass accepts, not the peak memory of the process (libpq holds each whole row). Only
PostgreSQL 17 is inspected (``scripts/package_target.py`` gates the major). Filtering, OID
normalisation and hashing happen in Python on the raw values, inside one repeatable-read,
read-only snapshot.

Identities. Every object identifier is resolved in the catalog it refers to: fixed per column
(``REFERENCES``, PostgreSQL 17's own catalog foreign keys) or named by the row's class column
(``OBJECT_ADDRESSES``). Routine references (``regproc``) are read in binary, as numbers, so two
overloads of one name stay apart. An installation OID (16384 and above) becomes the object's
natural key, a fixed column list per catalog (``NATURAL_KEYS``) resolved the same way; role,
tablespace and database OIDs become names. A reference that does not resolve, two objects with
one key, or a key that depends on itself refuses. A name that embeds an OID is replaced only
where its own row proves PostgreSQL generated it (a TOAST relation or index named after the
relation that owns it, an internal foreign-key trigger named after itself), and then by a
tagged JSON object, which no literal name (always a JSON string) can equal. Every other name
is compared literally. Parse trees owned by user objects carry installation OIDs; they are
compared deparsed in the later, trusted pass instead.

Privacy. Catalogs that hold other databases' or roles' settings, or connection options of
objects this pass never supports, are read by their identifying columns only
(``IDENTIFIERS_ONLY``): those values never reach the inspector.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from hashlib import sha256

from psycopg import pq, sql

CATALOG_NAMESPACE = 11  # pg_catalog
TOAST_NAMESPACE = 99  # pg_toast
FIRST_NORMAL_OID = 16384
PG_CLASS, PG_ATTRIBUTE, PG_INDEX, PG_DATABASE = 1259, 1249, 2610, 1262
# Accepted rows and raw value bytes. Measured on PostgreSQL 17.10 and 17.12 with the shipped
# head (8 December 2026): one collection accepts 42,183 rows and 5.7 MB of raw values (27,508
# rows, 4.1 MB on template0). Past these limits it refuses before the row over the budget is
# decoded. libpq has already received that row: this is not a bound on process memory.
MAX_ROWS = 200_000
MAX_BYTES = 64 * 1024 * 1024

# Catalogs not compared, with the reason. Shared catalogs not listed here must appear in
# THIS_DATABASE_ROWS, which keeps only the rows that describe this database.
EXCLUDED_CATALOGS: Mapping[str, str] = {
    "pg_statistic": "planner statistics rewritten by ANALYZE and autovacuum",
    "pg_statistic_ext_data": "extended statistics values rewritten by ANALYZE",
    "pg_largeobject": "large-object pages; the objects are compared in pg_largeobject_metadata",
    "pg_authid": "cluster-wide roles and credentials; the deployment fence owns role authority",
    "pg_auth_members": "cluster-wide role memberships; the deployment fence owns them",
    "pg_tablespace": "cluster-wide; the database default tablespace is compared by name",
    "pg_replication_origin": "cluster-wide replication progress",
    "pg_parameter_acl": "cluster-wide configuration grants; the deployment fence owns them",
}
# Columns not compared, with the reason. The last four are never selected at all.
EXCLUDED_COLUMNS: Mapping[tuple[str, str], str] = {
    ("pg_class", "relfilenode"): "physical file number assigned per installation",
    ("pg_class", "relpages"): "planner statistics updated by VACUUM and ANALYZE",
    ("pg_class", "reltuples"): "planner statistics updated by VACUUM and ANALYZE",
    ("pg_class", "relallvisible"): "planner statistics updated by VACUUM and ANALYZE",
    ("pg_database", "datname"): "installation name; the identity check binds it",
    ("pg_database", "datdba"): "database owner; the identity check binds it",
    ("pg_database", "datacl"): "database admission; the identity check and the fence bind it",
    ("pg_database", "datconnlimit"): "database admission; the identity check binds it",
    ("pg_database", "datallowconn"): "database admission; the identity check binds it",
    ("pg_database", "datistemplate"): "a template is refused by the identity query",
    ("pg_database", "dathasloginevt"): "screened from the maintenance session before login",
    ("pg_subscription", "subconninfo"): "credential; never selected",
    ("pg_user_mapping", "umoptions"): "credential; never selected",
    ("pg_attribute", "attmissingval"): (
        "a polymorphic value printed by its element type's output routine; never selected "
        "here. atthasmissing is compared, the value only in the trusted pass after the type "
        "screen"
    ),
    ("pg_attribute", "attfdwoptions"): (
        "foreign-column options, possibly credentials; never selected. Any foreign table "
        "refuses on pg_foreign_table"
    ),
}
_NEVER_SELECTED = frozenset(
    {
        ("pg_subscription", "subconninfo"),
        ("pg_user_mapping", "umoptions"),
        ("pg_attribute", "attmissingval"),
        ("pg_attribute", "attfdwoptions"),
    }
)
# Columns of these types are transaction ids, which differ between installations.
EXCLUDED_TYPES: Mapping[int, str] = {28: "xid", 5069: "xid8"}
# Shared catalogs: keep only rows about this database (column, optional class filter).
THIS_DATABASE_ROWS: Mapping[str, tuple[str, int | None]] = {
    "pg_database": ("oid", None),
    "pg_db_role_setting": ("setdatabase", None),
    "pg_shdepend": ("dbid", None),
    "pg_shdescription": ("objoid", PG_DATABASE),
    "pg_shseclabel": ("objoid", PG_DATABASE),
    "pg_subscription": ("subdbid", None),
}
# Read by these columns only. The others hold settings of other databases and roles, comments
# and labels of other databases, configuration of other databases (pg_database: this
# database's encoding, locale, ICU rules and tablespace are compared by the trusted pass, for
# this database only), or options of objects that are never supported here.
IDENTIFIERS_ONLY: Mapping[str, tuple[str, ...]] = {
    "pg_database": ("oid", "datname"),
    "pg_db_role_setting": ("setdatabase", "setrole"),
    "pg_shdescription": ("objoid", "classoid"),
    "pg_shseclabel": ("objoid", "classoid"),
    "pg_subscription": ("oid", "subdbid"),
    "pg_user_mapping": ("oid",),
    "pg_foreign_server": ("oid",),
    "pg_foreign_data_wrapper": ("oid",),
    "pg_foreign_table": ("ftrelid",),
    "pg_largeobject_metadata": ("oid",),
}
# Objects never supported: any row about this database refuses.
UNSUPPORTED = frozenset(
    {
        "pg_db_role_setting",
        "pg_shseclabel",
        "pg_subscription",
        "pg_user_mapping",
        "pg_foreign_server",
        "pg_foreign_data_wrapper",
        "pg_foreign_table",
        "pg_largeobject_metadata",
    }
)
# Only these columns of the two cluster-wide catalogs that name roles and tablespaces.
_MAPPING_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "pg_authid": ("oid", "rolname"),
    "pg_tablespace": ("oid", "spcname"),
}
_NAMES: Mapping[str, tuple[str, str]] = {
    "pg_authid": ("rolname", "role"),
    "pg_tablespace": ("spcname", "space"),
    "pg_database": ("datname", "database"),
}

# The catalog every object identifier column refers to: PostgreSQL 17's
# pg_get_catalog_foreign_keys(), single-column keys of the compared catalogs.
REFERENCES: Mapping[str, Mapping[str, str]] = {
    "pg_aggregate": {
        "aggcombinefn": "pg_proc",
        "aggdeserialfn": "pg_proc",
        "aggfinalfn": "pg_proc",
        "aggfnoid": "pg_proc",
        "aggmfinalfn": "pg_proc",
        "aggminvtransfn": "pg_proc",
        "aggmtransfn": "pg_proc",
        "aggmtranstype": "pg_type",
        "aggserialfn": "pg_proc",
        "aggsortop": "pg_operator",
        "aggtransfn": "pg_proc",
        "aggtranstype": "pg_type",
    },
    "pg_am": {"amhandler": "pg_proc"},
    "pg_amop": {
        "amopfamily": "pg_opfamily",
        "amoplefttype": "pg_type",
        "amopmethod": "pg_am",
        "amopopr": "pg_operator",
        "amoprighttype": "pg_type",
        "amopsortfamily": "pg_opfamily",
    },
    "pg_amproc": {
        "amproc": "pg_proc",
        "amprocfamily": "pg_opfamily",
        "amproclefttype": "pg_type",
        "amprocrighttype": "pg_type",
    },
    "pg_attrdef": {"adrelid": "pg_class"},
    "pg_attribute": {"attcollation": "pg_collation", "attrelid": "pg_class", "atttypid": "pg_type"},
    "pg_cast": {"castfunc": "pg_proc", "castsource": "pg_type", "casttarget": "pg_type"},
    "pg_class": {
        "relam": "pg_am",
        "relnamespace": "pg_namespace",
        "reloftype": "pg_type",
        "relowner": "pg_authid",
        "relrewrite": "pg_class",
        "reltablespace": "pg_tablespace",
        "reltoastrelid": "pg_class",
        "reltype": "pg_type",
    },
    "pg_collation": {"collnamespace": "pg_namespace", "collowner": "pg_authid"},
    "pg_constraint": {
        "conexclop": "pg_operator",
        "conffeqop": "pg_operator",
        "confrelid": "pg_class",
        "conindid": "pg_class",
        "connamespace": "pg_namespace",
        "conparentid": "pg_constraint",
        "conpfeqop": "pg_operator",
        "conppeqop": "pg_operator",
        "conrelid": "pg_class",
        "contypid": "pg_type",
    },
    "pg_conversion": {
        "connamespace": "pg_namespace",
        "conowner": "pg_authid",
        "conproc": "pg_proc",
    },
    "pg_database": {"datdba": "pg_authid", "dattablespace": "pg_tablespace"},
    "pg_db_role_setting": {"setdatabase": "pg_database", "setrole": "pg_authid"},
    "pg_default_acl": {"defaclnamespace": "pg_namespace", "defaclrole": "pg_authid"},
    "pg_depend": {"classid": "pg_class", "refclassid": "pg_class"},
    "pg_description": {"classoid": "pg_class"},
    "pg_enum": {"enumtypid": "pg_type"},
    "pg_event_trigger": {"evtfoid": "pg_proc", "evtowner": "pg_authid"},
    "pg_extension": {
        "extconfig": "pg_class",
        "extnamespace": "pg_namespace",
        "extowner": "pg_authid",
    },
    "pg_foreign_data_wrapper": {
        "fdwhandler": "pg_proc",
        "fdwowner": "pg_authid",
        "fdwvalidator": "pg_proc",
    },
    "pg_foreign_server": {"srvfdw": "pg_foreign_data_wrapper", "srvowner": "pg_authid"},
    "pg_foreign_table": {"ftrelid": "pg_class", "ftserver": "pg_foreign_server"},
    "pg_index": {
        "indclass": "pg_opclass",
        "indcollation": "pg_collation",
        "indexrelid": "pg_class",
        "indrelid": "pg_class",
    },
    "pg_inherits": {"inhparent": "pg_class", "inhrelid": "pg_class"},
    "pg_init_privs": {"classoid": "pg_class"},
    "pg_language": {
        "laninline": "pg_proc",
        "lanowner": "pg_authid",
        "lanplcallfoid": "pg_proc",
        "lanvalidator": "pg_proc",
    },
    "pg_largeobject_metadata": {"lomowner": "pg_authid"},
    "pg_namespace": {"nspowner": "pg_authid"},
    "pg_opclass": {
        "opcfamily": "pg_opfamily",
        "opcintype": "pg_type",
        "opckeytype": "pg_type",
        "opcmethod": "pg_am",
        "opcnamespace": "pg_namespace",
        "opcowner": "pg_authid",
    },
    "pg_operator": {
        "oprcode": "pg_proc",
        "oprcom": "pg_operator",
        "oprjoin": "pg_proc",
        "oprleft": "pg_type",
        "oprnamespace": "pg_namespace",
        "oprnegate": "pg_operator",
        "oprowner": "pg_authid",
        "oprrest": "pg_proc",
        "oprresult": "pg_type",
        "oprright": "pg_type",
    },
    "pg_opfamily": {"opfmethod": "pg_am", "opfnamespace": "pg_namespace", "opfowner": "pg_authid"},
    "pg_partitioned_table": {
        "partclass": "pg_opclass",
        "partcollation": "pg_collation",
        "partdefid": "pg_class",
        "partrelid": "pg_class",
    },
    "pg_policy": {"polrelid": "pg_class", "polroles": "pg_authid"},
    "pg_proc": {
        "proallargtypes": "pg_type",
        "proargtypes": "pg_type",
        "prolang": "pg_language",
        "pronamespace": "pg_namespace",
        "proowner": "pg_authid",
        "prorettype": "pg_type",
        "prosupport": "pg_proc",
        "protrftypes": "pg_type",
        "provariadic": "pg_type",
    },
    "pg_publication": {"pubowner": "pg_authid"},
    "pg_publication_namespace": {"pnnspid": "pg_namespace", "pnpubid": "pg_publication"},
    "pg_publication_rel": {"prpubid": "pg_publication", "prrelid": "pg_class"},
    "pg_range": {
        "rngcanonical": "pg_proc",
        "rngcollation": "pg_collation",
        "rngmultitypid": "pg_type",
        "rngsubdiff": "pg_proc",
        "rngsubopc": "pg_opclass",
        "rngsubtype": "pg_type",
        "rngtypid": "pg_type",
    },
    "pg_rewrite": {"ev_class": "pg_class"},
    "pg_seclabel": {"classoid": "pg_class"},
    "pg_sequence": {"seqrelid": "pg_class", "seqtypid": "pg_type"},
    "pg_shdepend": {"classid": "pg_class", "dbid": "pg_database", "refclassid": "pg_class"},
    "pg_shdescription": {"classoid": "pg_class"},
    "pg_shseclabel": {"classoid": "pg_class"},
    "pg_statistic_ext": {
        "stxnamespace": "pg_namespace",
        "stxowner": "pg_authid",
        "stxrelid": "pg_class",
    },
    "pg_subscription": {"subdbid": "pg_database", "subowner": "pg_authid"},
    "pg_subscription_rel": {"srrelid": "pg_class", "srsubid": "pg_subscription"},
    "pg_transform": {
        "trffromsql": "pg_proc",
        "trflang": "pg_language",
        "trftosql": "pg_proc",
        "trftype": "pg_type",
    },
    "pg_trigger": {
        "tgconstraint": "pg_constraint",
        "tgconstrindid": "pg_class",
        "tgconstrrelid": "pg_class",
        "tgfoid": "pg_proc",
        "tgparentid": "pg_trigger",
        "tgrelid": "pg_class",
    },
    "pg_ts_config": {
        "cfgnamespace": "pg_namespace",
        "cfgowner": "pg_authid",
        "cfgparser": "pg_ts_parser",
    },
    "pg_ts_config_map": {"mapcfg": "pg_ts_config", "mapdict": "pg_ts_dict"},
    "pg_ts_dict": {
        "dictnamespace": "pg_namespace",
        "dictowner": "pg_authid",
        "dicttemplate": "pg_ts_template",
    },
    "pg_ts_parser": {
        "prsend": "pg_proc",
        "prsheadline": "pg_proc",
        "prslextype": "pg_proc",
        "prsnamespace": "pg_namespace",
        "prsstart": "pg_proc",
        "prstoken": "pg_proc",
    },
    "pg_ts_template": {
        "tmplinit": "pg_proc",
        "tmpllexize": "pg_proc",
        "tmplnamespace": "pg_namespace",
    },
    "pg_type": {
        "typanalyze": "pg_proc",
        "typarray": "pg_type",
        "typbasetype": "pg_type",
        "typcollation": "pg_collation",
        "typelem": "pg_type",
        "typinput": "pg_proc",
        "typmodin": "pg_proc",
        "typmodout": "pg_proc",
        "typnamespace": "pg_namespace",
        "typoutput": "pg_proc",
        "typowner": "pg_authid",
        "typreceive": "pg_proc",
        "typrelid": "pg_class",
        "typsend": "pg_proc",
        "typsubscript": "pg_proc",
    },
    "pg_user_mapping": {"umserver": "pg_foreign_server", "umuser": "pg_authid"},
}
# Object addresses: (class column, object column). The class names the referenced catalog.
OBJECT_ADDRESSES: Mapping[str, tuple[tuple[str, str], ...]] = {
    "pg_depend": (("classid", "objid"), ("refclassid", "refobjid")),
    "pg_description": (("classoid", "objoid"),),
    "pg_init_privs": (("classoid", "objoid"),),
    "pg_seclabel": (("classoid", "objoid"),),
    "pg_shdepend": (("classid", "objid"), ("refclassid", "refobjid")),
    "pg_shdescription": (("classoid", "objoid"),),
    "pg_shseclabel": (("classoid", "objoid"),),
}
# Natural key of each compared catalog whose rows have an oid: fixed columns, each covering
# one of the catalog's unique indexes (pg_trigger adds what separates internal FK triggers).
NATURAL_KEYS: Mapping[str, tuple[str, ...]] = {
    "pg_am": ("amname",),
    "pg_amop": ("amopfamily", "amoplefttype", "amoprighttype", "amopstrategy"),
    "pg_amproc": ("amprocfamily", "amproclefttype", "amprocrighttype", "amprocnum"),
    "pg_attrdef": ("adrelid", "adnum"),
    "pg_cast": ("castsource", "casttarget"),
    "pg_class": ("relname", "relnamespace"),
    "pg_collation": ("collname", "collencoding", "collnamespace"),
    "pg_constraint": ("conrelid", "contypid", "conname"),
    "pg_conversion": ("conname", "connamespace"),
    "pg_default_acl": ("defaclrole", "defaclnamespace", "defaclobjtype"),
    "pg_enum": ("enumtypid", "enumlabel"),
    "pg_event_trigger": ("evtname",),
    "pg_extension": ("extname",),
    "pg_language": ("lanname",),
    "pg_namespace": ("nspname",),
    "pg_opclass": ("opcmethod", "opcname", "opcnamespace"),
    "pg_operator": ("oprname", "oprleft", "oprright", "oprnamespace"),
    "pg_opfamily": ("opfmethod", "opfname", "opfnamespace"),
    "pg_policy": ("polrelid", "polname"),
    "pg_proc": ("proname", "proargtypes", "pronamespace"),
    "pg_publication": ("pubname",),
    "pg_publication_namespace": ("pnnspid", "pnpubid"),
    "pg_publication_rel": ("prrelid", "prpubid"),
    "pg_rewrite": ("ev_class", "rulename"),
    "pg_statistic_ext": ("stxname", "stxnamespace"),
    "pg_transform": ("trftype", "trflang"),
    "pg_trigger": ("tgrelid", "tgname", "tgconstraint", "tgfoid", "tgtype"),
    "pg_ts_config": ("cfgname", "cfgnamespace"),
    "pg_ts_dict": ("dictname", "dictnamespace"),
    "pg_ts_parser": ("prsname", "prsnamespace"),
    "pg_ts_template": ("tmplname", "tmplnamespace"),
    "pg_type": ("typname", "typnamespace"),
}
# The column naming the object that owns each parse tree: a user object's tree carries
# installation OIDs and is compared deparsed in the trusted pass; any other is compared raw.
_TREE_OWNERS: Mapping[str, str] = {
    "pg_attrdef": "oid",
    "pg_class": "oid",
    "pg_constraint": "oid",
    "pg_index": "indexrelid",
    "pg_partitioned_table": "partrelid",
    "pg_policy": "oid",
    "pg_proc": "oid",
    "pg_publication_rel": "oid",
    "pg_rewrite": "oid",
    "pg_statistic_ext": "oid",
    "pg_trigger": "oid",
    "pg_type": "oid",
}
_BOOL, _CHAR, _NAME, _INT2, _INT4, _REGPROC, _TEXT, _OID = 16, 18, 19, 21, 23, 24, 25, 26
_OIDVECTOR, _OID_ARRAY, _NODE_TREE = 30, 1028, 194
_OID_KINDS = frozenset({_OID, _OIDVECTOR, _OID_ARRAY, _REGPROC})
# regprocedure, regoper, regoperator, regclass, regtype, regconfig, regdictionary,
# regnamespace, regrole, regcollation: no compared catalog uses them; one that does refuses.
_OTHER_REG_KINDS = frozenset({2202, 2203, 2204, 2205, 2206, 3734, 3769, 4089, 4096, 4191})
_BINARY_KINDS = frozenset({_BOOL, _CHAR, _NAME, _INT2, _INT4, _REGPROC, _TEXT, _OID})
_DEFERRED_TREE = "<user parse tree: compared deparsed>"
_NUMBER = re.compile(r"0|[1-9][0-9]{0,9}")
_TOAST_NAME = re.compile(r"pg_toast_(0|[1-9][0-9]{0,9})(_index)?")
_FK_TRIGGER_NAME = re.compile(r"(RI_ConstraintTrigger_[ac]_)(0|[1-9][0-9]{0,9})")
# PostgreSQL 17.12 (not 17.10) keeps a server-maintained version stamp in the options of
# attributes of relations with a row type; its number is installation-local, so only its
# presence is compared.
_ATTRIBUTE_STAMP = re.compile(r"(?<=[{,])pg_attver=(?:0|[1-9][0-9]{0,19})(?=[,}])")
_BEGIN = b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"


class CatalogueRefusal(Exception):
    """Fixed outcome: 'schema' (untrusted shape), 'read' (failure) or 'timeout'."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class _Catalog:
    oid: int
    name: str
    shared: bool
    columns: tuple[tuple[str, int, int], ...]  # name, type oid, attnum (selected only)


Row = dict[str, str | None]


@dataclass(slots=True)
class _Budget:
    """Rows and raw bytes collected so far; past the limit the collection refuses."""

    rows: int = 0
    size: int = 0

    def take(self, size: int) -> None:
        self.rows += 1
        self.size += size
        if self.rows > MAX_ROWS or self.size > MAX_BYTES:
            raise CatalogueRefusal("schema")


def _failure(result: pq.abc.PGresult) -> CatalogueRefusal:
    state = result.error_field(pq.DiagnosticField.SQLSTATE)
    return CatalogueRefusal("timeout" if state in (b"57014", b"55P03") else "read")


def _prepare(pgconn: pq.abc.PGconn, text: bytes) -> pq.abc.PGresult:
    """The only statement text this pass sends besides its snapshot commands."""
    return pgconn.prepare(b"", text)


def _command(pgconn: pq.abc.PGconn, text: bytes) -> pq.abc.PGresult:
    if text not in (_BEGIN, b"ROLLBACK"):
        raise CatalogueRefusal("read")
    return pgconn.exec_(text)


def _binary(kind: int, value: bytes) -> str:
    """Binary output of the few types a binary-read catalog may hold, as canonical text."""
    if kind in (_OID, _REGPROC) and len(value) == 4:
        return str(int.from_bytes(value, "big"))
    if kind in (_INT2, _INT4) and len(value) == (2 if kind == _INT2 else 4):
        return str(int.from_bytes(value, "big", signed=True))
    if kind == _BOOL and value in (b"\x00", b"\x01"):
        return "t" if value == b"\x01" else "f"
    if kind == _CHAR and len(value) == 1:
        return value.decode("latin-1")
    if kind in (_NAME, _TEXT):
        return value.decode()
    raise CatalogueRefusal("schema")


def _decode(kind: int, value: bytes | None, binary: bool) -> str | None:
    if value is None:
        return None
    try:
        return _binary(kind, value) if binary else value.decode()
    except UnicodeDecodeError:
        raise CatalogueRefusal("read") from None


def _select(
    pgconn: pq.abc.PGconn,
    catalog: _Catalog,
    budget: _Budget | None = None,
    *,
    binary: bool = False,
) -> list[Row]:
    """Describe, then run one column-list SELECT that must come from exactly this catalog."""
    budget = budget if budget is not None else _Budget()
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(sql.Identifier(name) for name, _, _ in catalog.columns),
        sql.Identifier("pg_catalog", catalog.name),
    )
    prepared = _prepare(pgconn, query.as_bytes(None))
    if prepared.status != pq.ExecStatus.COMMAND_OK:
        raise _failure(prepared)
    described = pgconn.describe_prepared(b"")
    if described.status != pq.ExecStatus.COMMAND_OK:
        raise _failure(described)
    if described.nfields != len(catalog.columns) or any(
        described.ftable(index) != catalog.oid
        or (attnum and described.ftablecol(index) != attnum)
        or described.ftype(index) != kind
        for index, (_, kind, attnum) in enumerate(catalog.columns)
    ):
        raise CatalogueRefusal("schema")
    pgconn.send_query_prepared(
        b"", None, result_format=pq.Format.BINARY if binary else pq.Format.TEXT
    )
    pgconn.set_single_row_mode()
    rows: list[Row] = []
    try:
        while (result := pgconn.get_result()) is not None:
            if result.status == pq.ExecStatus.TUPLES_OK:
                continue
            if result.status != pq.ExecStatus.SINGLE_TUPLE:
                raise _failure(result)
            # psycopg exposes no field length: one row's raw bytes are copied, then charged.
            values = [result.get_value(0, column) for column in range(len(catalog.columns))]
            budget.take(sum(len(value) for value in values if value is not None))
            rows.append(
                {
                    name: _decode(kind, value, binary)
                    for (name, kind, _), value in zip(catalog.columns, values, strict=True)
                }
            )
    except BaseException:
        with suppress(Exception):
            while pgconn.get_result() is not None:  # discard the rest of the stream
                pass
        raise
    return rows


def _read(pgconn: pq.abc.PGconn, catalog: _Catalog, budget: _Budget) -> list[Row]:
    """Read one catalog; routine references in binary, so overloads keep their identity."""
    routines = tuple(column for column in catalog.columns if column[1] == _REGPROC)
    if not routines:
        return _select(pgconn, catalog, budget)
    if all(kind in _BINARY_KINDS for _, kind, _ in catalog.columns):
        return _select(pgconn, catalog, budget, binary=True)
    own = tuple(column for column in catalog.columns if column[:2] == ("oid", _OID))
    if not own:
        raise CatalogueRefusal("schema")
    text = replace(catalog, columns=tuple(c for c in catalog.columns if c[1] != _REGPROC))
    rows = _select(pgconn, text, budget)
    numbers = _select(pgconn, replace(catalog, columns=own + routines), budget, binary=True)
    by_oid = {row["oid"]: row for row in numbers}
    if len(by_oid) != len(numbers) or len(rows) != len(numbers):
        raise CatalogueRefusal("schema")
    if {row["oid"] for row in rows} != set(by_oid):
        raise CatalogueRefusal("schema")
    return [{**row, **by_oid[row["oid"]]} for row in rows]


_PG_CLASS_COLUMNS = ("oid", "relname", "relnamespace", "relkind", "relisshared")
_PG_ATTRIBUTE_COLUMNS = ("attrelid", "attname", "atttypid", "attnum", "attisdropped")


def _bootstrap(pgconn: pq.abc.PGconn, budget: _Budget) -> tuple[list[Row], list[Row]]:
    # The two fixed-OID catalogs that describe every other one. Column types are fixed by
    # the server's own definition of pg_class and pg_attribute.
    classes = _select(
        pgconn,
        _Catalog(
            PG_CLASS,
            "pg_class",
            False,
            tuple(zip(_PG_CLASS_COLUMNS, (26, 19, 26, 18, 16), (0,) * 5, strict=True)),
        ),
        budget,
    )
    attributes = _select(
        pgconn,
        _Catalog(
            PG_ATTRIBUTE,
            "pg_attribute",
            False,
            tuple(zip(_PG_ATTRIBUTE_COLUMNS, (26, 19, 26, 21, 16), (0,) * 5, strict=True)),
        ),
        budget,
    )
    return classes, attributes


def catalogs(pgconn: pq.abc.PGconn, budget: _Budget | None = None) -> list[_Catalog]:
    """Every initdb base relation of pg_catalog, with its selected columns."""
    classes, attributes = _bootstrap(pgconn, budget if budget is not None else _Budget())
    columns: dict[int, list[tuple[str, int, int]]] = {}
    for attribute in attributes:
        number = int(attribute["attnum"] or 0)
        if attribute["attisdropped"] == "f" and number > 0:
            relation = int(attribute["attrelid"] or 0)
            kind = int(attribute["atttypid"] or 0)
            columns.setdefault(relation, []).append((attribute["attname"] or "", kind, number))
    found = []
    for row in classes:
        oid = int(row["oid"] or 0)
        if (
            int(row["relnamespace"] or 0) == CATALOG_NAMESPACE
            and row["relkind"] == "r"
            and oid < FIRST_NORMAL_OID
        ):
            name = row["relname"] or ""
            selected = tuple(
                sorted(
                    (column for column in columns.get(oid, ()) if _compared(name, column)),
                    key=lambda column: column[2],
                )
            )
            found.append(_Catalog(oid, name, row["relisshared"] == "t", selected))
    return sorted(found, key=lambda catalog: catalog.oid)


def _compared(catalog: str, column: tuple[str, int, int]) -> bool:
    # Selected: everything but never-selected columns and transaction ids; identifier lists
    # where a catalog holds values that must not reach the inspector. Other excluded columns
    # are still read (some name installation objects) but never hashed.
    name, kind, _ = column
    if catalog in IDENTIFIERS_ONLY:
        return name in IDENTIFIERS_ONLY[catalog]
    if catalog in _MAPPING_COLUMNS:
        return name in _MAPPING_COLUMNS[catalog]
    return (catalog, name) not in _NEVER_SELECTED and kind not in EXCLUDED_TYPES


@contextmanager
def _snapshot(pgconn: pq.abc.PGconn) -> Iterator[None]:
    begun = _command(pgconn, _BEGIN)
    if begun.status != pq.ExecStatus.COMMAND_OK:
        raise _failure(begun)
    try:
        yield
    finally:
        _command(pgconn, b"ROLLBACK")


def _number(value: str | None) -> int:
    if value is None or _NUMBER.fullmatch(value) is None or int(value) >= 2**32:
        raise CatalogueRefusal("schema")
    return int(value)


def _numbers(kind: int, value: str) -> list[int]:
    """Strict text forms: one number, a space-separated vector or a braced array."""
    if kind in (_OID, _REGPROC):
        return [_number(value)]
    if kind == _OIDVECTOR:
        return [_number(part) for part in value.split(" ")] if value else []
    if not (value.startswith("{") and value.endswith("}")):
        raise CatalogueRefusal("schema")
    return [_number(part) for part in value[1:-1].split(",")] if value != "{}" else []


@dataclass
class _Resolver:
    """Resolve every identifier in the catalog it refers to, by natural key or name."""

    database: int
    kinds: Mapping[str, Mapping[str, int]]
    classes: Mapping[int, str]  # catalog relation OID -> catalog name
    rows: Mapping[str, Mapping[int, Row]]  # keyed catalogs: oid -> row
    names: Mapping[str, Mapping[int, str]]  # pg_authid, pg_tablespace, pg_database
    toast_of: Mapping[int, int]  # TOAST relation -> relation that owns it
    index_of: Mapping[int, int]  # index -> indexed relation
    keys: dict[tuple[str, int], str] = field(default_factory=dict)
    pending: set[tuple[str, int]] = field(default_factory=set)

    def reference(self, catalog: str, number: int) -> str:
        if number < FIRST_NORMAL_OID:
            return str(number)
        if catalog == "pg_database" and number == self.database:
            return "<this database>"
        if catalog in self.names:
            name = self.names[catalog].get(number)
            if name is None:
                raise CatalogueRefusal("schema")
            return f"{_NAMES[catalog][1]}:{name}"
        return self.key(catalog, number)

    def key(self, catalog: str, number: int) -> str:
        address = (catalog, number)
        if address in self.keys:
            return self.keys[address]
        row = self.rows.get(catalog, {}).get(number)
        if row is None or address in self.pending:  # unresolved, or a key through itself
            raise CatalogueRefusal("schema")
        self.pending.add(address)
        natural = [self.value(catalog, name, row) for name in NATURAL_KEYS[catalog]]
        self.pending.discard(address)
        self.keys[address] = json.dumps([catalog, natural], separators=(",", ":"))
        return self.keys[address]

    def value(self, catalog: str, name: str, row: Row) -> str | list[str] | dict | None:
        kind, raw = self.kinds[catalog][name], row[name]
        if raw is None:
            return None
        if kind == _NODE_TREE:
            owner = _number(row[_TREE_OWNERS[catalog]])
            return _DEFERRED_TREE if owner >= FIRST_NORMAL_OID else raw
        if kind in _OID_KINDS:
            target = catalog if name == "oid" else self.target(catalog, name, row)
            resolved = [self.reference(target, number) for number in _numbers(kind, raw)]
            return resolved[0] if kind in (_OID, _REGPROC) else resolved
        rewrite = _GENERATED.get((catalog, name))
        return raw if rewrite is None else rewrite(self, row, raw)

    def target(self, catalog: str, name: str, row: Row) -> str:
        fixed = REFERENCES.get(catalog, {}).get(name)
        if fixed is not None:
            return fixed
        for class_column, object_column in OBJECT_ADDRESSES.get(catalog, ()):
            if object_column == name:
                referenced = self.classes.get(_number(row[class_column]))
                if referenced is not None:
                    return referenced
        raise CatalogueRefusal("schema")


def _toast_name(resolver: _Resolver, row: Row, raw: str) -> str | dict:
    """pg_toast_<owner>[_index], rewritten only for the TOAST relation the owner points to."""
    match = _TOAST_NAME.fullmatch(raw)
    if match is None or row["relnamespace"] != str(TOAST_NAMESPACE):
        return raw
    own = _number(row["oid"])
    if match.group(2) is None:
        relation = own if row["relkind"] == "t" else None
    else:
        relation = resolver.index_of.get(own) if row["relkind"] == "i" else None
    owner = int(match.group(1))
    if relation is None or resolver.toast_of.get(relation) != owner:
        return raw
    return {
        "generated": "toast index" if match.group(2) else "toast relation",
        "owner": resolver.reference("pg_class", owner),
    }


def _fk_trigger_name(resolver: _Resolver, row: Row, raw: str) -> str | dict:
    """RI_ConstraintTrigger_[ac]_<own oid> of an internal constraint trigger only."""
    match = _FK_TRIGGER_NAME.fullmatch(raw)
    if (
        match is None
        or row["tgisinternal"] != "t"
        or row["tgconstraint"] in (None, "0")
        or int(match.group(2)) != _number(row["oid"])
    ):
        return raw
    return {"generated": "foreign-key trigger", "prefix": match.group(1)}


def _attribute_options(resolver: _Resolver, row: Row, raw: str) -> str | dict:
    options, stamps = _ATTRIBUTE_STAMP.subn("pg_attver", raw)
    if stamps != 1:
        return raw
    return {"generated": "attribute version stamp", "options": options}


_GENERATED = {
    ("pg_class", "relname"): _toast_name,
    ("pg_trigger", "tgname"): _fk_trigger_name,
    ("pg_attribute", "attoptions"): _attribute_options,
}


def _unique(pairs: Iterator[tuple[int, int]]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for key, value in pairs:
        if mapping.setdefault(key, value) != value:
            raise CatalogueRefusal("schema")
    return mapping


def _resolver(read: Mapping[str, list[Row]], found: list[_Catalog], database: int) -> _Resolver:
    rows: dict[str, dict[int, Row]] = {}
    for name in NATURAL_KEYS:
        by_oid: dict[int, Row] = {}
        for row in read.get(name, ()):
            if by_oid.setdefault(_number(row["oid"]), row) is not row:
                raise CatalogueRefusal("schema")
        rows[name] = by_oid
    names: dict[str, dict[int, str]] = {}
    for catalog, (column, _) in _NAMES.items():
        names[catalog] = {}
        for row in read[catalog]:
            if names[catalog].setdefault(_number(row["oid"]), row[column] or "") != row[column]:
                raise CatalogueRefusal("schema")
    classes = read["pg_class"]
    return _Resolver(
        database,
        {catalog.name: {n: kind for n, kind, _ in catalog.columns} for catalog in found},
        {catalog.oid: catalog.name for catalog in found},
        rows,
        names,
        _unique(
            (_number(row["reltoastrelid"]), _number(row["oid"]))
            for row in classes
            if row["reltoastrelid"] != "0"
        ),
        _unique((_number(row["indexrelid"]), _number(row["indrelid"])) for row in read["pg_index"]),
    )


def _keyed(resolver: _Resolver) -> None:
    """Key every installation object up front: one key per object, never two objects."""
    for catalog, by_oid in resolver.rows.items():
        seen: dict[str, int] = {}
        for number in by_oid:
            if number >= FIRST_NORMAL_OID:
                key = resolver.key(catalog, number)
                if seen.setdefault(key, number) != number:
                    raise CatalogueRefusal("schema")


def _normalise(resolver: _Resolver, catalog: _Catalog, row: Row) -> str:
    values = [
        resolver.value(catalog.name, name, row)
        for name, _, _ in catalog.columns
        if (catalog.name, name) not in EXCLUDED_COLUMNS
    ]
    return json.dumps(values, separators=(",", ":"))


def _relevant(catalog: _Catalog, row: Row, database: int) -> bool:
    scope = THIS_DATABASE_ROWS.get(catalog.name)
    if scope is None:
        return True
    column, class_filter = scope
    if int(row.get(column) or 0) != database:
        return False
    return class_filter is None or int(row.get("classoid") or 0) == class_filter


def coverage_gaps(found: list[_Catalog]) -> tuple[set[str], set[str]]:
    """Shared catalogs neither scoped nor excluded; exclusions naming no catalog."""
    names = {catalog.name for catalog in found}
    unscoped = {
        catalog.name
        for catalog in found
        if catalog.shared
        and catalog.name not in THIS_DATABASE_ROWS
        and catalog.name not in EXCLUDED_CATALOGS
    }
    stale = (set(EXCLUDED_CATALOGS) | set(THIS_DATABASE_ROWS)) - names
    stale |= {catalog for catalog, _ in EXCLUDED_COLUMNS} - names
    return unscoped, stale


def classification_gaps(found: list[_Catalog]) -> set[str]:
    """Compared columns whose identity handling is not fixed above; each one refuses."""
    gaps = set()
    for catalog in found:
        if catalog.name in EXCLUDED_CATALOGS:
            continue
        kinds = {name: kind for name, kind, _ in catalog.columns}
        if "oid" in kinds and not (
            catalog.name in NATURAL_KEYS or catalog.name in UNSUPPORTED or catalog.name in _NAMES
        ):
            gaps.add(f"{catalog.name}: no natural key")
        if catalog.name in NATURAL_KEYS and set(NATURAL_KEYS[catalog.name]) - set(kinds):
            gaps.add(f"{catalog.name}: natural key not selected")
        addressed = {column for _, column in OBJECT_ADDRESSES.get(catalog.name, ())}
        for name, kind in kinds.items():
            if (catalog.name, name) in EXCLUDED_COLUMNS or name == "oid":
                continue
            if kind in _OTHER_REG_KINDS or (
                kind in _OID_KINDS
                and name not in REFERENCES.get(catalog.name, {})
                and name not in addressed
            ):
                gaps.add(f"{catalog.name}.{name}")
            if kind == _NODE_TREE and catalog.name not in _TREE_OWNERS:
                gaps.add(f"{catalog.name}.{name}")
    return gaps


def normalised_rows(pgconn: pq.abc.PGconn, database: str) -> tuple[dict[str, list[str]], int]:
    """Read and normalise every compared catalog; return rows per catalog and the DB OID."""
    budget = _Budget()
    with _snapshot(pgconn):
        found = catalogs(pgconn, budget)
        unscoped, _ = coverage_gaps(found)
        if unscoped or classification_gaps(found):
            raise CatalogueRefusal("schema")
        read = {
            catalog.name: _read(pgconn, catalog, budget)
            for catalog in found
            if catalog.name not in EXCLUDED_CATALOGS or catalog.name in _MAPPING_COLUMNS
        }
    matching = [row for row in read["pg_database"] if row["datname"] == database]
    if len(matching) != 1:
        raise CatalogueRefusal("schema")
    oid = _number(matching[0]["oid"])
    compared = [catalog for catalog in found if catalog.name not in EXCLUDED_CATALOGS]
    for catalog in compared:
        if catalog.name in UNSUPPORTED and any(
            _relevant(catalog, row, oid) for row in read[catalog.name]
        ):
            raise CatalogueRefusal("schema")
    resolver = _resolver(read, found, oid)
    _keyed(resolver)
    normalised = {
        catalog.name: sorted(
            _normalise(resolver, catalog, row)
            for row in read[catalog.name]
            if _relevant(catalog, row, oid)
        )
        for catalog in compared
    }
    return normalised, oid


def raw_fingerprint(pgconn: pq.abc.PGconn, database: str) -> tuple[str, int]:
    """Return (sha256, database OID) of the raw catalogue as seen by this connection."""
    normalised, oid = normalised_rows(pgconn, database)
    digest = sha256()
    for name in sorted(normalised):
        digest.update(name.encode() + b"\0")
        for row in normalised[name]:
            digest.update(row.encode() + b"\n")
    return digest.hexdigest(), oid
