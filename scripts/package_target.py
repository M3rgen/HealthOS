"""Read-only admission and session ownership for an offline package target.

Order of the passes, and what each may assume
---------------------------------------------
0. Maintenance session (database ``postgres``, the operator's trusted database). Ordinary
   startup options; then fixed queries prove the database, the user and superuser status
   before the private logging settings and the target-name advisory lock. From shared
   catalogs it resolves the target's identity and refuses a login event trigger or any
   database or role-in-database setting or a database encoding other than UTF-8, and checks
   that no other session uses the target. Only then does the fence callback run. Assumes: the
   maintenance database is trusted.
1. Inspector session on the target, started with ``event_triggers=off``, a pinned
   ``search_path``, ``client_encoding=UTF8`` and read-only, timed-out transactions. The
   negotiated client and server encodings are checked from the startup parameter status. Its
   backend is identified from the maintenance session (database OID, user, client backend),
   not by SQL in the target. It sends no SQL until pass 2.
2. Raw pass (``scripts/package_fingerprint.py``): only ``SELECT <columns> FROM
   pg_catalog.<catalog>`` statements, each described before it runs, inside one repeatable-read
   snapshot. No view, operator, function, cast, WHERE clause or deparser. Every initdb base
   catalog is compared, normalised, to the independent clean reference, except a listed set
   with reasons. A mismatch refuses before anything else runs in the target. Assumes only the
   server binaries, the bootstrap catalogue names and the output routines of the bootstrap
   types it reads; PostgreSQL resolves those from the target's own catalogs for every
   result, so they cannot be verified before the first read. Changing them takes a superuser
   editing system catalogs directly; type output and planner callbacks can only be C code.
3. Trusted pass: after pass 2 proved every bootstrap function, operator, cast, type and view
   equal to the reference and no user type or routine handler exists, the definition
   fingerprint deparses user definitions, then the stamp, seed, row, statistics and sequence
   probes run.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from typing import LiteralString, cast
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL

from app.db.postgres import LOCK_NAMESPACES, advisory_key
from app.services.archive.package.catalog import TABLE_CATALOG
from app.services.archive.package.receipts import RECEIPT_TABLES
from scripts import package_fingerprint
from scripts.verify_package import _disk_backed

LOCK_NAMESPACE = LOCK_NAMESPACES["package_import"]
_MAINTENANCE = "postgres"
_RESERVED_DATABASES = {_MAINTENANCE, "template0", "template1"}
_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
# An ordinary login may set these. The maintenance session proves superuser with them first.
_SESSION_OPTIONS = (
    "-c search_path=pg_catalog -c row_security=off "
    r"-c default_transaction_read_only=on -c default_transaction_isolation=read\ committed "
    "-c lock_timeout=2s -c statement_timeout=5s -c jit=off -c TimeZone=America/Los_Angeles "
    "-c log_parameter_max_length_on_error=0 -c bytea_output=hex -c extra_float_digits=1"
)
# Superuser-only: private logging, and no PG17 login event trigger runs at inspector startup.
_PRIVILEGED = (
    ("log_parameter_max_length", "0"),
    ("log_error_verbosity", "terse"),
    ("event_triggers", "off"),
)
_OPTIONS = _SESSION_OPTIONS + "".join(f" -c {name}={value}" for name, value in _PRIVILEGED)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Every run directory's marker, naming its invocation (and, once reserved, its record).
_MARKER = "invocation.json"
_UTF8 = "UTF8"
# The catalogue layout, references and keys in scripts/package_fingerprint.py were reviewed for
# this server major only; any other major is refused before a catalogue is read.
SUPPORTED_MAJOR = 17
_MESSAGES = {
    "collision": ("Private candidate name is already in use / Özel aday adı zaten kullanımda"),
    "fence": "Offline admission is unproven / Çevrimdışı bağlantı kısıtı doğrulanamadı",
    "journal": "Recovery journal requires review / Kurtarma günlüğü incelenmeli",
    "lock_lost": "Target reservation was lost / Hedef ayırması kaybedildi",
    "nonempty": "Target is already used / Hedef daha önce kullanılmış",
    "target_busy": "Target is busy / Hedef şu anda kullanımda",
    "target_identity": "Wrong target installation / Hedef kurulum kimliği uyuşmuyor",
    "target_read": "Cannot inspect the target / Hedef denetlenemedi",
    "target_schema": "Target differs from the virgin schema / Hedef şema boş kurulumdan farklı",
    "target_timeout": "Target inspection timed out / Hedef denetimi zaman aşımına uğradı",
}


class TargetRefusal(ValueError):
    """Fixed refusal for the future command's exit-2 boundary."""

    def __init__(self, code: str):
        self.code = code
        # Set by reserve_target when this invocation's own journal record was left unretired
        # (the holder was lost): recovery is required, whatever the code says.
        self.record_kept = False
        super().__init__(_MESSAGES[code])


@dataclass(frozen=True, slots=True)
class VirginSchema:
    """Independent, clean template0/migration evidence from the installation's operator."""

    head: str | None
    raw_sha256: str
    catalogue_sha256: str
    sequences: tuple[tuple[str, str, int], ...]


@dataclass(frozen=True, slots=True)
class OfflineInstallation:
    """Trusted one-shot configuration. The fence verifier must establish external admission."""

    url: URL = field(repr=False)
    project: UUID
    cluster_identifier: int
    database_oid: int
    owner: str
    virgin_schemas: Mapping[str | None, VirginSchema]
    # Host-persistent, operator-private (0700) directory shared by every importer of this
    # installation. It is keyed by cluster and target name, never by invocation scratch.
    journal_directory: Path
    # Independently recorded identity of that directory (journal-store.json), written once by
    # provision_journal_store. A different mount, or an empty one, lacks it and is refused.
    journal_store: UUID
    # Must not log in to the target with a privileged role: it runs only after the
    # maintenance screen and before the inspector connects.
    fence_check: Callable[[], bool] = field(repr=False)


@dataclass(frozen=True, slots=True)
class DatabaseIdentity:
    cluster_identifier: int
    name: str
    oid: int
    owner: str
    allow_connections: bool
    connection_limit: int
    acl: str | None


@dataclass(frozen=True, slots=True)
class PrivateRun:
    name: str
    directory: Path
    root_fd: int
    directory_fd: int

    def write(self, name: str, document: dict, *, exclusive: bool = False) -> None:
        _record(self.directory_fd, name, document, exclusive=exclusive)


def _record(
    directory_fd: int,
    name: str,
    document: dict,
    *,
    exclusive: bool,
    linked: Callable[[], None] | None = None,
) -> None:
    """Write a whole document durably. ``linked`` runs as soon as the name holds it, before
    the directory fsync that may still fail."""
    temporary = ".journal-" + uuid4().hex
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(document, file, sort_keys=True, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        if exclusive:
            os.link(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        else:
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        if linked is not None:
            linked()
        os.fsync(directory_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory_fd)


@contextmanager
def private_run(root: Path) -> Iterator[PrivateRun]:
    """Own only this invocation's private disk directory, never a prior journal.

    The process's umask is never changed: it is process-wide, so overlapping runs or an
    interrupt between changing and restoring it would leak. Every file and directory the run
    creates carries its own private mode instead (0600 files, 0700 directories: os.open with a
    mode, tempfile's mkstemp and mkdtemp, the verifier's pre-created index; SQLite's own
    temporary files are created 0600 and deleted on open).
    """
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        info = os.fstat(root_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("private scratch required")
        if not _disk_backed(os.path.realpath(root)):
            raise OSError("disk-backed scratch required")
        invocation = uuid4().hex
        name = f"healthos-import-{invocation}"
        os.mkdir(name, 0o700, dir_fd=root_fd)
        try:
            run_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
        except BaseException:
            os.rmdir(name, dir_fd=root_fd)
            raise
        try:
            os.fsync(root_fd)
            run = PrivateRun(invocation, root / name, root_fd, run_fd)
            run.write(_MARKER, {"phase": "input", "invocation": invocation})
            yield run
        finally:
            # Also when H1 kept its record (a lost holder): payloads first and durable, the
            # marker last, as recovery removes them. An interruption leaves a run that still
            # names its record, or an empty one; a failure keeps the marker and the directory.
            try:
                _empty_directory(run_fd)
            finally:
                os.close(run_fd)
            os.rmdir(name, dir_fd=root_fd)
    finally:
        try:
            os.fsync(root_fd)
        finally:
            os.close(root_fd)


@contextmanager
def inspection_connection(url: URL) -> Iterator[psycopg.Connection]:
    """Start with private read-only settings before any catalogue or stamp query."""
    with psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False),
        options=_OPTIONS,
        connect_timeout=5,
        autocommit=True,
        application_name="healthos-package-reservation",
        client_encoding=_UTF8,
    ) as connection:
        _utf8_channel(connection, server=True)
        yield connection


def _utf8_channel(connection: psycopg.Connection, *, server: bool) -> None:
    """Startup parameter status only, no SQL: values arrive as UTF-8, from a UTF-8 database
    on the supported server major."""
    if connection.info.server_version // 10000 != SUPPORTED_MAJOR:
        raise TargetRefusal("target_schema")
    status = connection.info.parameter_status
    if status("client_encoding") != _UTF8 or (server and status("server_encoding") != _UTF8):
        raise TargetRefusal("target_schema")


_IDENTITY = """
SELECT system_identifier, datname::text, oid, pg_get_userbyid(datdba),
       datallowconn, datconnlimit, datacl::text
FROM pg_control_system(), pg_database
WHERE datname = %s AND NOT datistemplate
"""
# Every backend on the target counts except autovacuum workers, which are server maintenance
# and not client sessions. Walsenders bound to the target and those of unknown database count.
_SESSIONS = """
SELECT EXISTS (
    SELECT 1 FROM pg_stat_activity WHERE datid = %(oid)s AND pid IS DISTINCT FROM %(pid)s
        AND backend_type IS DISTINCT FROM 'autovacuum worker'
    UNION ALL SELECT 1 FROM pg_prepared_xacts WHERE database = %(name)s
    UNION ALL SELECT 1 FROM pg_replication_slots WHERE datoid = %(oid)s
    UNION ALL SELECT 1 FROM pg_stat_replication JOIN pg_stat_activity USING (pid)
              WHERE datid IS NULL OR datid = %(oid)s
)
"""
# Read from the trusted maintenance session before any target login: login event triggers and
# any database or role-in-database setting would change what a target session runs.
_SCREEN = """
SELECT NOT dathasloginevt
    AND NOT EXISTS (SELECT 1 FROM pg_db_role_setting WHERE setdatabase = d.oid)
    AND pg_encoding_to_char(d.encoding) = 'UTF8'
FROM pg_database d WHERE d.oid = %s
"""
_HELD = """
SELECT pg_backend_pid() = %s AND EXISTS (
    SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
    AND pid = pg_backend_pid()
    AND database = (SELECT oid FROM pg_database WHERE datname=current_database())
    AND classid = %s::oid AND objid = %s::oid AND objsubid = 2
    AND granted AND mode = 'ExclusiveLock'
)
"""
# Read in the trusted maintenance database only; pg_authid is not readable by a non-superuser.
_ADMIN = "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user"
_INSPECTOR = """
SELECT ARRAY[datid::bigint::text, usename::text, backend_type]
FROM pg_catalog.pg_stat_activity WHERE pid = %s
"""
_TRY_LOCK = "SELECT pg_try_advisory_lock(%s, %s)"
_UNLOCK = "SELECT pg_advisory_unlock(%s, %s)"

# Query raw catalogue identities only, before any deparser: a user type or routine handler
# could otherwise run while a definition is rendered. Allowed user types are enums, relation
# row types and their generated arrays. Shipped migrations create an enum and extended
# statistics, and template0 has the two pg_settings rules: those are compared in the
# fingerprint below. The clean migration fixture is independent of the target.
_EXTRA_OBJECTS = """
SELECT EXISTS (
    SELECT 1 FROM pg_type t
        WHERE t.oid >= 16384 AND t.typtype <> 'e' AND t.typrelid = 0
        AND NOT (t.typcategory = 'A' AND t.typinput = 'array_in'::regproc
            AND t.typoutput = 'array_out'::regproc
            AND t.typsubscript = 'array_subscript_handler'::regproc
            AND EXISTS (SELECT 1 FROM pg_type e WHERE e.oid = t.typelem AND e.typarray = t.oid
                AND (e.typtype = 'e' OR e.typrelid <> 0)))
    UNION ALL SELECT 1 FROM pg_type WHERE GREATEST(typinput::oid, typoutput::oid,
        typreceive::oid, typsend::oid, typmodin::oid, typmodout::oid, typanalyze::oid,
        typsubscript::oid) >= 16384
    UNION ALL SELECT 1 FROM pg_proc WHERE prosupport::oid >= 16384
    UNION ALL SELECT 1 FROM pg_am WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_amop WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_amproc WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_transform
    UNION ALL SELECT 1 FROM pg_seclabel
    UNION ALL SELECT 1 FROM pg_shseclabel WHERE classoid = 'pg_database'::regclass
        AND objoid = (SELECT oid FROM pg_database WHERE datname=current_database())
    UNION ALL SELECT 1 FROM pg_largeobject_metadata
    UNION ALL SELECT 1 FROM pg_foreign_data_wrapper
    UNION ALL SELECT 1 FROM pg_foreign_server
    UNION ALL SELECT 1 FROM pg_event_trigger
    UNION ALL SELECT 1 FROM pg_policy
    UNION ALL SELECT 1 FROM pg_publication
    UNION ALL SELECT 1 FROM pg_subscription WHERE subdbid =
        (SELECT oid FROM pg_database WHERE datname=current_database())
    UNION ALL SELECT 1 FROM pg_default_acl
    UNION ALL SELECT 1 FROM pg_inherits
    UNION ALL SELECT 1 FROM pg_rewrite WHERE oid >= 16384 AND rulename <> '_RETURN'
    UNION ALL SELECT 1 FROM pg_cast WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_operator WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_collation WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_conversion WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_opclass WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_opfamily WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_ts_config WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_ts_dict WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_ts_parser WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_ts_template WHERE oid >= 16384
    UNION ALL SELECT 1 FROM pg_language WHERE oid >= 16384
)
"""
_NAMESPACE: LiteralString = "(n.oid >= 16384 OR n.nspname = 'public') AND n.nspname <> 'pg_toast'"
_RELATION: LiteralString = f"({_NAMESPACE} OR c.oid >= 16384) AND n.nspname <> 'pg_toast'"
_CATALOGUE: dict[str, LiteralString] = {
    "namespaces": f"""
        SELECT nspname, pg_get_userbyid(nspowner) AS owner, nspacl
        FROM pg_namespace n WHERE {_NAMESPACE}
    """,
    "relations": f"""
        SELECT nspname, relname, relkind, pg_get_userbyid(relowner) AS owner, relacl,
               relpersistence, relrowsecurity, relforcerowsecurity, relreplident, reloptions,
               (SELECT t.reloptions FROM pg_class t WHERE t.oid=c.reltoastrelid) AS toast,
               amname, COALESCE(spcname, '') AS tablespace,
               CASE WHEN relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid) END AS definition
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_am am ON am.oid=c.relam LEFT JOIN pg_tablespace ts ON ts.oid=c.reltablespace
        WHERE {_RELATION}
    """,
    "columns": f"""
        SELECT n.nspname, relname, attname, attnum, format_type(atttypid, atttypmod) AS type,
               attnotnull, attidentity, attgenerated, attisdropped, attstorage, attcompression,
               attstattarget, attacl, coll.collname, cn.nspname AS collation_schema,
               pg_get_expr(adbin, adrelid) AS default_expression,
               (SELECT array_agg(
                    regexp_replace(o, '^pg_attver=(0|[1-9][0-9]{{0,19}})$', 'pg_attver')
                    ORDER BY n)
                FROM unnest(attoptions) WITH ORDINALITY u(o, n)) AS attoptions,
               CASE WHEN atthasmissing THEN attmissingval::text END AS missing_value
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_collation coll ON coll.oid=a.attcollation
        LEFT JOIN pg_namespace cn ON cn.oid=coll.collnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE {_RELATION} AND attnum > 0
    """,
    "constraints": f"""
        SELECT nspname, relname, conname, contype, convalidated,
               pg_get_constraintdef(k.oid) AS definition
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE {_RELATION}
    """,
    "indexes": f"""
        SELECT nspname, relname, indisvalid, indisready, indislive, indisclustered,
               pg_get_indexdef(c.oid) AS definition
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE {_RELATION}
    """,
    "triggers": f"""
        SELECT nspname, relname, tgname, tgenabled, pg_get_triggerdef(t.oid) AS definition
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE {_RELATION} AND NOT tgisinternal
    """,
    "fk_triggers": f"""
        SELECT nspname, relname, k.conname, tgenabled, tgtype, tgdeferrable, tginitdeferred,
               tgfoid::regprocedure::text AS function
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_constraint k ON k.oid=t.tgconstraint
        WHERE {_RELATION} AND tgisinternal
    """,
    "functions": f"""
        SELECT nspname, proname, pg_get_userbyid(proowner) AS owner, proacl, prokind,
               CASE WHEN prokind <> 'a' THEN pg_get_functiondef(p.oid) END AS definition
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE {_NAMESPACE} OR p.oid >= 16384 OR EXISTS (
            SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass
                AND d.objid=p.oid AND d.refclassid='pg_extension'::regclass AND d.deptype='e')
    """,
    "sequences": """
        SELECT n.nspname, c.relname, seqtypid::regtype::text AS type,
               seqstart, seqincrement, seqmin, seqmax, seqcache, seqcycle,
               pn.nspname AS owner_schema, parent.relname AS owner_table, a.attname AS owner_column,
               d.deptype
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_depend d ON d.classid='pg_class'::regclass AND d.objid=c.oid
            AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a', 'i')
        LEFT JOIN pg_class parent ON parent.oid=d.refobjid
        LEFT JOIN pg_namespace pn ON pn.oid=parent.relnamespace
        LEFT JOIN pg_attribute a ON a.attrelid=parent.oid AND a.attnum=d.refobjsubid
    """,
    "enums": """
        SELECT nspname, typname, pg_get_userbyid(typowner) AS owner, typacl,
               ARRAY(SELECT enumlabel::text FROM pg_enum e WHERE e.enumtypid=t.oid
                     ORDER BY enumsortorder) AS labels
        FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
        WHERE t.oid >= 16384 AND typtype = 'e'
    """,
    "statistics": """
        SELECT nspname, stxname, pg_get_userbyid(stxowner) AS owner, stxstattarget, stxkind,
               pg_get_statisticsobjdef(s.oid) AS definition
        FROM pg_statistic_ext s JOIN pg_namespace n ON n.oid=s.stxnamespace
    """,
    "extensions": """
        SELECT extname, extversion, nspname, pg_get_userbyid(extowner) AS owner, extrelocatable,
               ARRAY(SELECT c::regclass::text FROM unnest(extconfig) c) AS config, extcondition
        FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
    """,
    "extension_members": """
        SELECT pg_describe_object(d.classid, d.objid, d.objsubid) AS object, e.extname
        FROM pg_depend d JOIN pg_extension e ON e.oid=d.refobjid
        WHERE d.refclassid='pg_extension'::regclass AND d.deptype='e'
    """,
    "rules": """
        SELECT nspname, relname, rulename, ev_type, ev_enabled, is_instead,
               pg_get_ruledef(r.oid) AS definition
        FROM pg_rewrite r JOIN pg_class c ON c.oid=r.ev_class
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE rulename <> '_RETURN'
    """,
    "comments": """
        SELECT pg_describe_object(classoid, objoid, objsubid) AS object, description
        FROM pg_description
        UNION ALL SELECT 'database', description FROM pg_shdescription
        WHERE classoid='pg_database'::regclass
            AND objoid=(SELECT oid FROM pg_database WHERE datname=current_database())
    """,
    # Grants anywhere, including on bootstrap objects, normalized to stable names.
    "privileges": """
        SELECT 'routine' AS kind, oid::regprocedure::text AS object, proacl::text AS acl
            FROM pg_proc WHERE proacl IS NOT NULL
        UNION ALL SELECT 'relation', oid::regclass::text, relacl::text
            FROM pg_class WHERE relacl IS NOT NULL
        UNION ALL SELECT 'column', attrelid::regclass::text || '.' || attname, attacl::text
            FROM pg_attribute WHERE attacl IS NOT NULL
        UNION ALL SELECT 'namespace', nspname::text, nspacl::text
            FROM pg_namespace WHERE nspacl IS NOT NULL
        UNION ALL SELECT 'type', oid::regtype::text, typacl::text
            FROM pg_type WHERE typacl IS NOT NULL
        UNION ALL SELECT 'language', lanname::text, lanacl::text
            FROM pg_language WHERE lanacl IS NOT NULL
    """,
    # Properties ALTER FUNCTION, ALTER OPERATOR and ALTER TYPE can change on bootstrap objects.
    "bootstrap_routines": """
        SELECT oid::regprocedure::text AS routine, pg_get_userbyid(proowner) AS owner,
               provolatile, proisstrict, prosecdef, proleakproof, proparallel, procost,
               prorows, proconfig, prosupport::text AS support, prosrc, probin
        FROM pg_proc WHERE oid < 16384
    """,
    "bootstrap_operators": """
        SELECT oid::regoperator::text AS operator, pg_get_userbyid(oprowner) AS owner,
               oprcode::text AS code, oprrest::text AS restrict, oprjoin::text AS join,
               oprcom, oprnegate, oprcanmerge, oprcanhash
        FROM pg_operator WHERE oid < 16384
    """,
    "bootstrap_types": """
        SELECT oid::regtype::text AS type, pg_get_userbyid(typowner) AS owner, typstorage,
               typreceive::text, typsend::text, typmodin::text, typmodout::text,
               typanalyze::text, typsubscript::text
        FROM pg_type WHERE oid < 16384
    """,
    "database": """
        SELECT pg_encoding_to_char(encoding) AS encoding, datlocprovider, datcollate, datctype,
               datlocale, daticurules, datcollversion, spcname AS tablespace
        FROM pg_database d JOIN pg_tablespace s ON s.oid=d.dattablespace
        WHERE datname=current_database()
    """,
}
_BASE_TABLES = f"""
SELECT nspname, relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE {_RELATION} AND relkind IN ('r', 'p', 'f')
"""
_SEQUENCE_STARTS = """
SELECT nspname, relname, seqstart FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
JOIN pg_namespace n ON n.oid=c.relnamespace ORDER BY nspname, relname
"""
_STAMP = "SELECT version_num FROM ONLY public.alembic_version LIMIT 2"
_SEED = """
SELECT count(*) = 1 AND COALESCE(bool_and(valid), false) FROM (
    SELECT (id = 1 AND created_at IS NOT NULL AND updated_at = created_at
        AND last_reconciliation_started_at IS NULL AND last_reconciliation_success_at IS NULL
        AND last_reconciliation_failure_at IS NULL AND last_recovery_attempt_at IS NULL
        AND last_recovery_success_at IS NULL AND last_recovery_failure_at IS NULL
        AND last_recovery_error IS NULL) AS valid
    FROM ONLY public.reliability_state LIMIT 2
) seed
"""


def _value(connection: psycopg.Connection, query, parameters=None):
    row = connection.execute(query, parameters).fetchone()
    if row is None:
        raise TargetRefusal("target_read")
    return row[0]


def _catalogue_digest(connection: psycopg.Connection) -> str:
    if _value(connection, _EXTRA_OBJECTS):
        raise TargetRefusal("target_schema")
    digest = sha256()
    for name, query in _CATALOGUE.items():
        rows = connection.execute(
            sql.SQL("SELECT sha256(convert_to(row_to_json(v)::text, 'UTF8')) FROM ({}) v").format(
                sql.SQL(query)
            )
        )
        digest.update(name.encode() + b"\0")
        for value in sorted(bytes(row[0]) for row in rows):
            digest.update(value)
    return digest.hexdigest()


def _base_tables(head: str | None) -> frozenset[str]:
    if head is None:
        return frozenset()
    if head not in RECEIPT_TABLES:
        raise TargetRefusal("target_schema")
    names = set(TABLE_CATALOG)
    if "package_imports" not in RECEIPT_TABLES[head]:
        names.remove("package_imports")
    if "archive_redactions" not in RECEIPT_TABLES[head]:
        names.remove("archive_redactions")
    if "context_journal_entries" not in RECEIPT_TABLES[head]:
        names -= {"context_journal_entries", "context_journal_labels"}
    if head in ("20261203_0055_apple_packages", "20261203_0056_context_journal"):
        names.remove("plugin_read_source_grants")
    # 0063 created the civil-day index of Google summaries; earlier heads have no such table.
    if head < "20261213_0063_daily_validity":
        names.remove("google_summary_discordant_days")
    return frozenset(names)


def _probe_rows(connection: psycopg.Connection, head: str | None) -> None:
    if head is None:
        return
    if connection.execute(_STAMP).fetchall() != [(head,)]:
        raise TargetRefusal("target_schema")
    if not _value(connection, _SEED):
        raise TargetRefusal("nonempty")
    for name in sorted(_base_tables(head) - {"alembic_version", "reliability_state"}):
        query = sql.SQL("SELECT EXISTS (SELECT 1 FROM ONLY {})").format(
            sql.Identifier("public", name)
        )
        if _value(connection, query):
            raise TargetRefusal("nonempty")


# Which relations carry planner statistics, never their sampled values. PostgreSQL 17 keeps a
# table's statistics when ANALYZE finds it empty, so they outlive deleted rows. A clean
# migration and seed, analysed or not, has statistics only for the stamp and seed tables.
_STATISTICS = """
SELECT EXISTS (
    SELECT 1 FROM pg_statistic s
    LEFT JOIN pg_index i ON i.indexrelid = s.starelid
    JOIN pg_class c ON c.oid = COALESCE(i.indrelid, s.starelid)
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE s.starelid >= 16384
        AND NOT (n.nspname = 'public' AND c.relname::text = ANY (%(seeded)s))
    UNION ALL
    SELECT 1 FROM pg_statistic_ext_data d JOIN pg_statistic_ext e ON e.oid = d.stxoid
    JOIN pg_class c ON c.oid = e.stxrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE NOT (n.nspname = 'public' AND c.relname::text = ANY (%(seeded)s))
)
"""
_SEEDED = ["alembic_version", "reliability_state"]


def _probe_statistics(connection: psycopg.Connection, head: str | None) -> None:
    seeded = _SEEDED if head is not None else []
    if _value(connection, _STATISTICS, {"seeded": seeded}):
        raise TargetRefusal("nonempty")


def _probe_sequences(connection: psycopg.Connection, reference: VirginSchema) -> None:
    if tuple(connection.execute(_SEQUENCE_STARTS)) != reference.sequences:
        raise TargetRefusal("target_schema")
    for schema, name, start in reference.sequences:
        query = sql.SQL("SELECT last_value = %s AND NOT is_called FROM {}").format(
            sql.Identifier(schema, name)
        )
        if not _value(connection, query, (start,)):
            raise TargetRefusal("nonempty")


_TEMPLATE0 = f"""
SELECT NOT (
    EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE {_RELATION})
    OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
               WHERE {_NAMESPACE} OR p.oid >= 16384 AND n.nspname <> 'pg_catalog')
    OR EXISTS (SELECT 1 FROM pg_namespace n WHERE {_NAMESPACE} AND nspname <> 'public')
    OR EXISTS (SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql')
)
"""


def _raw(connection: psycopg.Connection) -> tuple[str, int]:
    try:
        return package_fingerprint.raw_fingerprint(connection.pgconn, connection.info.dbname)
    except package_fingerprint.CatalogueRefusal as refusal:
        codes = {"schema": "target_schema", "timeout": "target_timeout"}
        raise TargetRefusal(codes.get(refusal.code, "target_read")) from None


def capture_virgin_schema(connection: psycopg.Connection, head: str | None) -> VirginSchema:
    """Read an independently prepared, trusted clean template0/migration fixture."""
    raw, _ = _raw(connection)
    if head is None and not _value(connection, _TEMPLATE0):
        raise TargetRefusal("target_schema")
    if set(connection.execute(_BASE_TABLES)) != {("public", name) for name in _base_tables(head)}:
        raise TargetRefusal("target_schema")
    reference = VirginSchema(
        head,
        raw,
        _catalogue_digest(connection),
        tuple(connection.execute(_SEQUENCE_STARTS)),
    )
    _probe_rows(connection, head)
    _probe_statistics(connection, head)
    _probe_sequences(connection, reference)
    return reference


def _virginity(connection: psycopg.Connection, references: Mapping, oid: int) -> VirginSchema:
    raw, seen = _raw(connection)
    if seen != oid:
        raise TargetRefusal("target_identity")
    trusted = [
        ref for head, ref in references.items() if ref.head == head and ref.raw_sha256 == raw
    ]
    if not trusted:
        raise TargetRefusal("target_schema")
    # Pass 2 proved the bootstrap catalogue: deparsers and operators are now the shipped ones.
    digest = _catalogue_digest(connection)
    matching = [ref for ref in trusted if ref.catalogue_sha256 == digest]
    if not matching:
        raise TargetRefusal("target_schema")
    # Some shipped heads have the same physical schema. Read only the trusted stamp
    # once a reference has established the full catalogue, before probing any data.
    stamp = connection.execute(_STAMP).fetchall() if matching[0].head is not None else []
    head = stamp[0][0] if len(stamp) == 1 else None
    for reference in matching:
        if reference.head == head:
            if head is None and not _value(connection, _TEMPLATE0):
                raise TargetRefusal("target_schema")
            _probe_rows(connection, head)
            _probe_statistics(connection, head)
            _probe_sequences(connection, reference)
            return reference
    raise TargetRefusal("target_schema")


def _target_name(config: OfflineInstallation) -> str:
    name = config.url.database
    if (
        config.url.get_backend_name() != "postgresql"
        or not name
        or not _NAME.fullmatch(name)
        or name in _RESERVED_DATABASES
        or config.database_oid <= 0
        or config.cluster_identifier <= 0
        or not config.owner
        or not config.url.username
        or not isinstance(config.project, UUID)
        or config.project.int == 0
    ):
        raise TargetRefusal("target_identity")
    return name


def _assert_fence(config: OfflineInstallation) -> None:
    try:
        fenced = config.fence_check() is True
    except Exception:
        raise TargetRefusal("fence") from None
    if not config.virgin_schemas or not fenced:
        raise TargetRefusal("fence")


@contextmanager
def _maintenance(config: OfflineInstallation) -> Iterator[psycopg.Connection]:
    """Prove a superuser with ordinary startup options, then apply the private settings."""
    with psycopg.connect(
        config.url.set(drivername="postgresql", database=_MAINTENANCE).render_as_string(
            hide_password=False
        ),
        options=_SESSION_OPTIONS,
        connect_timeout=5,
        autocommit=True,
        application_name="healthos-package-reservation",
        client_encoding=_UTF8,
    ) as connection:
        _utf8_channel(connection, server=False)
        if (
            _value(connection, "SELECT current_database()") != _MAINTENANCE
            or _value(connection, "SELECT current_user::text") != config.url.username
            or not _value(connection, _ADMIN)
        ):
            raise TargetRefusal("target_identity")
        for name, value in _PRIVILEGED:
            connection.execute("SELECT set_config(%s, %s, false)", (name, value))
        yield connection


def _screen(connection: psycopg.Connection, identity: DatabaseIdentity) -> None:
    if not _value(connection, _SCREEN, (identity.oid,)):
        raise TargetRefusal("target_schema")


def _identity(connection: psycopg.Connection, name: str) -> DatabaseIdentity:
    row = connection.execute(_IDENTITY, (name,)).fetchone()
    if row is None:
        raise TargetRefusal("target_identity")
    return DatabaseIdentity(*row)


def _busy(
    connection: psycopg.Connection, identity: DatabaseIdentity, pid: int | None = None
) -> None:
    parameters = {"oid": identity.oid, "pid": pid, "name": identity.name}
    if _value(connection, _SESSIONS, parameters):
        raise TargetRefusal("target_busy")


_BACKEND_GONE = "SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid = %s)"
_EXIT_WAIT = 5.0


def _await_backend_exit(connection: psycopg.Connection, pid: int) -> None:
    """Bounded: a backend still present after the wait is refused by the check that follows."""
    deadline = time.monotonic() + _EXIT_WAIT
    while not _value(connection, _BACKEND_GONE, (pid,)) and time.monotonic() < deadline:
        time.sleep(0.05)


def _database_refusal(error: psycopg.Error, *, lost: bool = False) -> TargetRefusal:
    if error.sqlstate in {"55P03", "57014"}:
        return TargetRefusal("target_timeout")
    return TargetRefusal("lock_lost" if lost else "target_read")


class Reservation:
    """One exact physical holder. Its loss cannot be repaired by reconnecting."""

    def __init__(
        self,
        connection: psycopg.Connection,
        config: OfflineInstallation,
        identity: DatabaseIdentity,
    ):
        self._connection = connection
        self._config = config
        self.identity = identity
        self.pid = connection.info.backend_pid
        self.lock_key = advisory_key(identity.name)
        self._valid = True
        self._reference: VirginSchema | None = None
        self.journal: JournalRecord | None = None

    @property
    def maintenance(self) -> psycopg.Connection:
        """The holder session itself, only while it still owns the target-name lock."""
        if not self._valid:
            raise TargetRefusal("lock_lost")
        self._check_holder()
        return self._connection

    def recheck(self) -> VirginSchema:
        """Check exclusive admission, original identity, no other clients and virginity."""
        if not self._valid:
            raise TargetRefusal("lock_lost")
        try:
            _target_name(self._config)
            self._check_holder()
            self._check_destination()
            _assert_fence(self._config)
            with inspection_connection(self._config.url) as inspector:
                # Identify the inspector from the maintenance session: no SQL in the target yet.
                pid = inspector.info.backend_pid
                if _value(self._connection, _INSPECTOR, (pid,)) != [
                    str(self.identity.oid),
                    self._config.url.username,
                    "client backend",
                ]:
                    raise TargetRefusal("target_identity")
                _busy(self._connection, self.identity, pid)
                reference = _virginity(inspector, self._config.virgin_schemas, self.identity.oid)
            # The server ends the closed inspector's backend a moment later: wait for that one
            # pid only, then repeat the full check, which still refuses every other client.
            _await_backend_exit(self._connection, pid)
            self._check_holder()
            self._check_destination()
            if self._reference is not None and reference != self._reference:
                raise TargetRefusal("target_schema")
            self._reference = reference
            return reference
        except psycopg.Error as error:
            self._valid = False
            raise _database_refusal(error) from None
        except BaseException:
            self._valid = False
            raise

    def _check_holder(self) -> None:
        try:
            held = _value(
                self._connection, _HELD, (self.pid, LOCK_NAMESPACE, self.lock_key % 2**32)
            )
        except psycopg.Error as error:
            raise _database_refusal(error, lost=True) from None
        if not held:
            raise TargetRefusal("lock_lost")

    def _check_destination(self) -> None:
        if _identity(self._connection, self.identity.name) != self.identity:
            raise TargetRefusal("target_identity")
        _busy(self._connection, self.identity)
        _screen(self._connection, self.identity)

    def holds(self) -> bool:
        """True only while this exact session still owns the target-name lock."""
        try:
            self._check_holder()
        except TargetRefusal:
            return False
        return True

    def close(self) -> None:
        self._valid = False
        with suppress(psycopg.Error):
            self._connection.execute(_UNLOCK, (LOCK_NAMESPACE, self.lock_key))
        self._connection.close()


_JOURNAL_LIMIT = 64 * 1024
_STORE = "journal-store.json"
_INVOCATION = re.compile(r"[0-9a-f]{32}")
_LOCK_WAIT = 30.0
_RECORD = frozenset(
    {
        "phase",
        "project",
        "invocation",
        "directory",
        "target",
        "private_namespace",
        "manifest_sha256",
        "scratch",
        "scratch_identity",
    }
)
_TARGET_TYPES = {
    "cluster_identifier": (int,),
    "name": (str,),
    "oid": (int,),
    "owner": (str,),
    "allow_connections": (bool,),
    "connection_limit": (int,),
    "acl": (str, type(None)),
}
_RECONCILED = ("cluster_identifier", "name", "oid", "owner")


def _journal_name(cluster_identifier: int, name: str) -> str:
    return f"package-target-{sha256(f'{cluster_identifier}/{name}'.encode()).hexdigest()}.json"


def _store_document(config: OfflineInstallation) -> dict:
    return {
        "format": 1,
        "store": config.journal_store.hex,
        "project": config.project.hex,
        "cluster_identifier": config.cluster_identifier,
        "target": config.url.database,
    }


@contextmanager
def _private_directory(config: OfflineInstallation) -> Iterator[int]:
    root = config.journal_directory
    descriptor = os.open(root, _DIR_FLAGS)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("private journal directory required")
        if not _disk_backed(os.path.realpath(root)):
            raise OSError("disk-backed journal directory required")
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _journal_root(config: OfflineInstallation) -> Iterator[int]:
    """Open the installation's journal store and prove it is the one this config names."""
    with _private_directory(config) as descriptor:
        if not _same(_read_json(descriptor, _STORE), _store_document(config)):
            raise TargetRefusal("journal")
        yield descriptor


def provision_journal_store(config: OfflineInstallation) -> None:
    """Operator step, once per installation: bind its private journal directory to it.

    Idempotent for the same configuration; a directory bound to anything else is refused.
    """
    try:
        _target_name(config)
        with _private_directory(config) as descriptor:
            existing = _read_json(descriptor, _STORE)
            if existing is None:
                _record(descriptor, _STORE, _store_document(config), exclusive=True)
            elif not _same(existing, _store_document(config)):
                raise TargetRefusal("journal")
    except OSError:
        raise TargetRefusal("journal") from None


@contextmanager
def _journal_lock(root_fd: int, filename: str) -> Iterator[None]:
    """Host-side lock that serialises creation, retirement and reconciliation per target."""
    descriptor = os.open(
        filename.removesuffix(".json") + ".lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
        dir_fd=root_fd,
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise TargetRefusal("journal")
        deadline = time.monotonic() + _LOCK_WAIT
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TargetRefusal("journal") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _read_json(root_fd: int, filename: str) -> dict | None:
    try:
        descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > _JOURNAL_LIMIT
        ):
            raise TargetRefusal("journal")
        try:
            document = json.loads(
                file.read(_JOURNAL_LIMIT + 1).decode("utf-8"),
                object_pairs_hook=_object,
                parse_float=_no_float,
                parse_constant=_no_float,
            )
        except (ValueError, RecursionError):
            # Malformed, not UTF-8, a duplicate key at any depth, a float, NaN or nesting
            # deeper than the parser's limit: the file stays, byte for byte, for review.
            raise TargetRefusal("journal") from None
    return document if isinstance(document, dict) else {}


def _object(pairs: list[tuple[str, object]]) -> dict:
    document: dict = {}
    for key, value in pairs:
        if key in document:
            raise ValueError("duplicate key")
        document[key] = value
    return document


def _no_float(text: str) -> None:
    raise ValueError("journal documents hold no floats")


def _same(document: dict | None, expected: dict) -> bool:
    """Type-strict equality: True is not 1, as Python's == would have it."""
    canonical = {"sort_keys": True, "separators": (",", ":")}
    return document is not None and json.dumps(document, **canonical) == json.dumps(
        expected, **canonical
    )


def _holds(connection: psycopg.Connection, pid: int, name: str) -> bool:
    """This exact physical session still holds the granted exclusive target-name lock."""
    try:
        return bool(_value(connection, _HELD, (pid, LOCK_NAMESPACE, advisory_key(name) % 2**32)))
    except (psycopg.Error, TargetRefusal):
        return False


def _valid_record(document: dict, config: OfflineInstallation, identity: DatabaseIdentity) -> bool:
    """A complete H1 record for this project and target, in phase reserved, and nothing else."""
    invocation = document.get("invocation")
    target = document.get("target")
    if set(document) != _RECORD or not isinstance(invocation, str) or not isinstance(target, dict):
        return False
    if set(target) != set(_TARGET_TYPES) or any(
        type(target[key]) not in kinds for key, kinds in _TARGET_TYPES.items()
    ):
        return False
    expected = asdict(identity)
    return (
        document["phase"] == "reserved"
        and document["project"] == config.project.hex
        and _INVOCATION.fullmatch(invocation) is not None
        and document["directory"] == f"healthos-import-{invocation}"
        and document["private_namespace"] == f"healthos_package_{invocation}"
        and isinstance(document["manifest_sha256"], str)
        and _DIGEST.fullmatch(document["manifest_sha256"]) is not None
        and isinstance(document["scratch"], str)
        and os.path.isabs(document["scratch"])
        and isinstance(document["scratch_identity"], list)
        and len(document["scratch_identity"]) == 2
        and all(type(part) is int for part in document["scratch_identity"])
        and all(target[key] == expected[key] for key in _RECONCILED)
    )


@contextmanager
def _journal(run: PrivateRun, config: OfflineInstallation, reservation: Reservation, pin: str):
    identity = reservation.identity
    filename = _journal_name(identity.cluster_identifier, identity.name)
    document = {
        "phase": "reserved",
        "project": config.project.hex,
        "invocation": run.name,
        "directory": run.directory.name,
        "target": asdict(identity),
        "private_namespace": f"healthos_package_{run.name}",
        "manifest_sha256": pin,
        # The run's scratch root, so recovery can find and remove its plaintext.
        "scratch": os.path.realpath(run.directory.parent),
        # Device and inode of that root, from the run's own open descriptor: a directory put
        # in its place later is not the run's root.
        "scratch_identity": list(_directory_identity(run.root_fd)),
    }
    with _journal_root(config) as root_fd:
        record = JournalRecord(root_fd, filename, document, reservation)

        def owned() -> None:
            # From the link on, the record is this invocation's, durable yet or not: a later
            # failure leaves it unretired and the refusal says recovery is required.
            reservation.journal = record

        with _journal_lock(root_fd, filename):
            try:
                _record(root_fd, filename, document, exclusive=True, linked=owned)
            except FileExistsError:
                raise TargetRefusal("journal") from None
        completed = False
        try:
            run.write("invocation.json", document)
            yield
            completed = True
        finally:
            # Under the host lock no successor can create or reconcile a record. Retire only
            # this exact record, and only while this session still owns the PG lock; a lost
            # or ambiguous holder leaves it for reconcile_reservation.
            with _journal_lock(root_fd, filename):
                if reservation.holds():
                    if _is_record(root_fd, filename, document):
                        # No plaintext may outlive the record that leads recovery to it.
                        _clear_run(run)
                        os.unlink(filename, dir_fd=root_fd)
                        os.fsync(root_fd)
                        record.retired = True
                    elif completed:
                        raise TargetRefusal("journal")


class JournalRecord:
    """This invocation's own record. Only the live holder advances it, under the host lock.

    H2 records a private candidate here before creating it and restores the exact reserved
    document after verified cleanup, so H1's orderly retirement still applies.
    """

    def __init__(self, root_fd: int, filename: str, reserved: dict, reservation: Reservation):
        self._root_fd = root_fd
        self._filename = filename
        self._reserved = reserved
        self._reservation = reservation
        self.current = reserved
        # Set only once H1's orderly exit has removed this record: anything else, in either
        # phase, leaves it for recovery.
        self.retired = False

    @property
    def private_namespace(self) -> str:
        return self._reserved["private_namespace"]

    @property
    def manifest_sha256(self) -> str:
        """The verified package pin this reservation was journaled with."""
        return self._reserved["manifest_sha256"]

    @property
    def directory(self) -> str:
        """This invocation's private run directory name under the scratch root."""
        return self._reserved["directory"]

    def advance(self, candidate: dict | None) -> None:
        document = (
            self._reserved
            if candidate is None
            else {**self._reserved, "phase": "candidate", "candidate": candidate}
        )
        with _journal_lock(self._root_fd, self._filename):
            if not self._reservation.holds():
                raise TargetRefusal("lock_lost")
            if not _is_record(self._root_fd, self._filename, self.current):
                raise TargetRefusal("journal")
            _record(self._root_fd, self._filename, document, exclusive=False)
            self.current = document


_CANDIDATE = frozenset({"name", "role", "database_oid", "role_oid", "owner"})


def _valid_candidate(candidate: object, namespace: str) -> bool:
    return (
        isinstance(candidate, dict)
        and set(candidate) == _CANDIDATE
        and candidate["name"] == namespace
        and candidate["role"] == f"{namespace}_loader"
        and isinstance(candidate["owner"], str)
        and all(
            candidate[key] is None or (type(candidate[key]) is int and candidate[key] > 0)
            for key in ("database_oid", "role_oid")
        )
    )


def cluster_statement(maintenance: psycopg.Connection, statement: sql.Composed) -> None:
    """One candidate/role DDL statement on the read-only-by-default maintenance session."""
    maintenance.execute("SET default_transaction_read_only = off")
    try:
        maintenance.execute(statement)
    finally:
        maintenance.execute("SET default_transaction_read_only = on")


def drop_recorded(
    maintenance: psycopg.Connection,
    kind: str,
    name: str,
    recorded: int | None,
    owner: str | None = None,
) -> bool:
    """Drop one object only if it carries the recorded OID (and, for a database, the recorded
    owner). False: a stranger, or an object handed to someone else, stays."""
    catalogue, statement = (
        (
            "SELECT oid, pg_get_userbyid(datdba)::text FROM pg_catalog.pg_database "
            "WHERE datname = %s",
            "DROP DATABASE {} WITH (FORCE)",
        )
        if kind == "database"
        else (
            "SELECT oid, NULL::text FROM pg_catalog.pg_roles WHERE rolname = %s",
            "DROP ROLE {}",
        )
    )
    row = maintenance.execute(catalogue, (name,)).fetchone()
    if row is None:
        return True
    if row[0] != recorded or (kind == "database" and row[1] != owner):
        return False
    try:
        cluster_statement(maintenance, sql.SQL(statement).format(sql.Identifier(name)))
    except psycopg.errors.DependentObjectsStillExist:
        # A role still granted something in a database that had to be kept: keep it too.
        return False
    return True


def discard_candidate(maintenance: psycopg.Connection, candidate: dict) -> None:
    """Drop only the recorded candidate database and loader role, each by recorded OID.

    The two are handled independently. An object under the recorded name without a matching
    recorded OID may belong to someone else, or to a crash before its OID was journaled: it
    stays for operator review, and the refusal comes after the other object was handled.
    """
    database = drop_recorded(
        maintenance, "database", candidate["name"], candidate["database_oid"], candidate["owner"]
    )
    role = drop_recorded(maintenance, "role", candidate["role"], candidate["role_oid"])
    if not (database and role):
        raise TargetRefusal("journal")


def _is_record(root_fd: int, filename: str, document: dict) -> bool:
    """The file still holds exactly this record; anything ambiguous stays for review."""
    try:
        return _same(_read_json(root_fd, filename), document)
    except TargetRefusal:
        return False


def _acquire(maintenance: psycopg.Connection, config: OfflineInstallation) -> DatabaseIdentity:
    name = _target_name(config)
    with maintenance.transaction():
        if not _value(maintenance, _TRY_LOCK, (LOCK_NAMESPACE, advisory_key(name))):
            raise TargetRefusal("target_busy")
        identity = _identity(maintenance, name)
        if (
            identity.cluster_identifier != config.cluster_identifier
            or identity.oid != config.database_oid
            or identity.owner != config.owner
            or not identity.allow_connections
        ):
            raise TargetRefusal("target_identity")
    return identity


@contextmanager
def reserve_target(
    config: OfflineInstallation, run: PrivateRun, manifest_sha256: str
) -> Iterator[Reservation]:
    """Reserve this target name on postgres until the context closes its physical session."""
    reservation: Reservation | None = None
    try:
        _target_name(config)
        if not _DIGEST.fullmatch(manifest_sha256):
            raise TargetRefusal("journal")
        with _maintenance(config) as maintenance:
            identity = _acquire(maintenance, config)
            _screen(maintenance, identity)
            _assert_fence(config)
            reservation = Reservation(maintenance, config, identity)
            try:
                with _journal(run, config, reservation, manifest_sha256):
                    reservation.recheck()
                    yield reservation
            finally:
                reservation.close()
    except TargetRefusal as refusal:
        refusal.record_kept = _record_kept(reservation)
        raise
    except psycopg.Error as error:
        refusal = _database_refusal(error)
        refusal.record_kept = _record_kept(reservation)
        raise refusal from None
    except OSError:
        refusal = TargetRefusal("journal")
        refusal.record_kept = _record_kept(reservation)
        raise refusal from None


def _record_kept(reservation: Reservation | None) -> bool:
    """This invocation journaled its own record and H1's exit could not retire it."""
    journal = None if reservation is None else reservation.journal
    return journal is not None and not journal.retired


def reconcile_reservation(config: OfflineInstallation) -> None:
    """The one recovery entry point: retire what a dead invocation left, under the target lock.

    Phase ``reserved`` (H1) recorded no candidate, role or target change. Phase ``candidate``
    (H2) also drops exactly the recorded candidate database and loader role by recorded OID.
    The dead run's private directory under the recorded scratch root is validated and removed
    before the record is retired. A record that is not complete for this project
    and target identity, or an object without its recorded OID, stays for operator review.
    The virgin target is never touched.
    """
    try:
        with _maintenance(config) as maintenance:
            identity = _acquire(maintenance, config)
            unlock = (LOCK_NAMESPACE, advisory_key(identity.name))
            try:
                _retire_stale(maintenance, config, identity)
            except BaseException:
                with suppress(psycopg.Error):  # a lost session has released the lock already
                    maintenance.execute(_UNLOCK, unlock)
                raise
            maintenance.execute(_UNLOCK, unlock)
    except psycopg.Error as error:
        raise _database_refusal(error) from None
    except OSError:
        raise TargetRefusal("journal") from None


def _stale_candidate(
    document: dict, config: OfflineInstallation, identity: DatabaseIdentity
) -> dict | None:
    """The recorded candidate of a valid record, None for phase reserved; else refuse."""
    if document.get("phase") == "reserved" and _valid_record(document, config, identity):
        return None
    reserved = {key: value for key, value in document.items() if key != "candidate"}
    reserved["phase"] = "reserved"
    candidate = document.get("candidate")
    if (
        document.get("phase") != "candidate"
        or not _valid_record(reserved, config, identity)
        or not _valid_candidate(candidate, reserved["private_namespace"])
    ):
        raise TargetRefusal("journal")
    return cast(dict, candidate)


def _directory_identity(descriptor: int) -> tuple[int, int]:
    info = os.fstat(descriptor)
    return info.st_dev, info.st_ino


def _empty_directory(directory_fd: int) -> None:
    """Remove a run's payloads and make that durable, then its marker last: a kill in between
    leaves a run that still names its record, so a retry can finish."""
    names = os.listdir(directory_fd)
    for name in sorted(name for name in names if name != _MARKER):
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            rmtree(name, dir_fd=directory_fd)
        else:
            os.unlink(name, dir_fd=directory_fd)
    os.fsync(directory_fd)
    if _MARKER in names:
        os.unlink(_MARKER, dir_fd=directory_fd)
        os.fsync(directory_fd)


def _clear_run(run: PrivateRun) -> None:
    """Remove everything inside this invocation's run directory, keeping the directory."""
    _empty_directory(run.directory_fd)


def _run_markers(document: dict) -> tuple[dict, ...]:
    """The markers a run directory of this record can hold. A candidate exists only after H1
    wrote its reserved document into the run, so phase candidate accepts that one alone."""
    reserved = {key: value for key, value in document.items() if key != "candidate"}
    reserved["phase"] = "reserved"
    if document.get("phase") == "candidate":
        return (reserved,)
    return {"phase": "input", "invocation": document["invocation"]}, reserved


def _remove_run(document: dict) -> None:
    """Remove the dead run's private directory under the recorded scratch root.

    A missing root, a run that is not an owned 0700 directory, or a marker of another record
    refuses and keeps the record. An absent or empty run directory is already clean.
    """
    try:
        root_fd = os.open(document["scratch"], _DIR_FLAGS)
    except FileNotFoundError:
        raise TargetRefusal("journal") from None
    try:
        info = os.fstat(root_fd)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or list(_directory_identity(root_fd)) != document["scratch_identity"]
        ):
            raise TargetRefusal("journal")
        name = document["directory"]
        try:
            run = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if (
            not stat.S_ISDIR(run.st_mode)
            or run.st_uid != os.geteuid()
            or stat.S_IMODE(run.st_mode) != 0o700
        ):
            raise TargetRefusal("journal")
        run_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
        try:
            empty = not os.listdir(run_fd)
            marker = None if empty else _read_json(run_fd, _MARKER)
            if not empty and not any(
                _same(marker, expected) for expected in _run_markers(document)
            ):
                raise TargetRefusal("journal")
            _empty_directory(run_fd)
        finally:
            os.close(run_fd)
        os.rmdir(name, dir_fd=root_fd)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)


def _retire_stale(
    maintenance: psycopg.Connection,
    config: OfflineInstallation,
    identity: DatabaseIdentity,
) -> None:
    pid = maintenance.info.backend_pid
    filename = _journal_name(identity.cluster_identifier, identity.name)
    with _journal_root(config) as root_fd, _journal_lock(root_fd, filename):
        document = _read_json(root_fd, filename)
        if document is None:
            return
        candidate = _stale_candidate(document, config, identity)
        # This session may have lost the PostgreSQL lock while it waited for the host lock;
        # a successor could then own the target and this record. Prove the lock first.
        if not _holds(maintenance, pid, identity.name):
            raise TargetRefusal("lock_lost")
        # Plaintext first: a refusal here keeps every recorded object and the record.
        _remove_run(document)
        if candidate is not None:
            discard_candidate(maintenance, candidate)
        os.unlink(filename, dir_fd=root_fd)
        os.fsync(root_fd)
