"""SQLite's test-only SQL and transaction/pool restrictions.

Nothing in the application installs this adapter. Tests opt in from conftest; PostgreSQL
integration tests continue to use the production implementation.
"""

import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import sqlite3
from collections import deque
from collections.abc import Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, date, datetime
from functools import cache
from itertools import chain, islice
from time import monotonic
from typing import Any
from uuid import UUID

from sqlalchemy import (
    LargeBinary,
    Pool,
    String,
    Text,
    Uuid,
    and_,
    case,
    cast,
    event,
    func,
    inspect,
    literal,
    select,
    text,
    type_coerce,
    union_all,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.util.concurrency import await_only

from app.core.daily_operands import exact_operand
from app.core.fit import FIT_DEVICE_NAME, FIT_FILE, MAX_FIT_BYTES
from app.core.normalization import parse_datetime
from app.core.plugin_sql_result import SQL_BYTES
from app.db.archive_ownership import archive_fact_parameter
from app.db.archive_projection import (
    APPLE_REFERENCE_BYTES,
    APPLE_REFERENCE_OCCURRENCES,
    GARMIN_ACCOUNT_MEMBERS,
    project_archive_json,
)
from app.db.dialect import DATABASES, PostgreSQL, finish_plugin_cleanup, suppress_private_sql
from app.parsers.common import parse_date

_ARCHIVE_FRAGMENTS = """
WITH RECURSIVE tree(path, parent, member, kind, value) AS (
    SELECT '', NULL, NULL, CASE WHEN json_valid(raw_json) THEN json_type(raw_json)
                                ELSE 'invalid' END, raw_json
    FROM archive_admitted
    UNION ALL
    SELECT t.path || '1' ||
           CASE t.kind WHEN 'object' THEN hex(CAST(e.key AS BLOB))
                       ELSE printf('%016x', e.key) END || '/',
           t.path, CASE t.kind WHEN 'object' THEN json_quote(e.key) END, e.type,
           CASE WHEN e.type IN ('real', 'integer') THEN t.value -> e.fullkey
                WHEN e.type = 'text' THEN json_quote(e.value)
                WHEN e.type IN ('true', 'false', 'null') THEN e.type ELSE e.value END
    FROM tree t JOIN json_each(CASE WHEN t.kind IN ('array', 'object') THEN t.value ELSE '[]' END) e
), ordered AS (
    SELECT *, row_number() OVER (PARTITION BY parent ORDER BY path COLLATE BINARY) AS sibling
    FROM tree WHERE kind <> 'invalid'
), tokens AS (
    SELECT path || '0' AS sort, 0 AS number,
           CASE WHEN sibling > 1 THEN ',' ELSE '' END ||
           coalesce(member || ':', '') ||
           CASE kind WHEN 'array' THEN '[' WHEN 'object' THEN '{'
                     WHEN 'real' THEN '' WHEN 'integer' THEN ''
                     ELSE CASE WHEN parent IS NULL AND kind = 'text'
                               THEN json_quote(json_extract(value, '$')) ELSE value END
           END AS value, (sibling > 1) + (member IS NOT NULL) AS spaces
    FROM ordered
    UNION ALL SELECT path || '1', 1, value, 0 FROM ordered WHERE kind IN ('real', 'integer')
    UNION ALL
    SELECT path || '2', 0, CASE kind WHEN 'array' THEN ']' ELSE '}' END, 0
    FROM ordered WHERE kind IN ('array', 'object')
), pieces(sort, number, value, part, spaces) AS (
    SELECT sort, number, CAST(value AS BLOB), 0, spaces
    FROM tokens WHERE length(CAST(value AS BLOB)) > 0
    UNION ALL SELECT sort, number, value, part + 4096, 0 FROM pieces
    WHERE part + 4096 < length(value)
)
SELECT sort, number, part, substr(value, part + 1, 4096) AS piece, spaces FROM pieces
UNION ALL SELECT '', 0, -1, X'', 0 FROM tree WHERE kind = 'invalid'
"""


def _archive_uuid_text(value):
    if not isinstance(value, str) or len(value) != 32:
        return None
    try:
        return str(UUID(hex=value))
    except ValueError:
        return None


def _retained_date_number(spelling: str) -> int | None:
    if spelling.startswith("-"):
        return None
    mantissa, _, exponent = spelling.lower().partition("e")
    whole, _, fraction = mantissa.partition(".")
    coefficient = whole + fraction
    digits = coefficient.lstrip("0")
    if not digits:
        return None
    # Keep cancellation possible while bounding the accumulator by the input length.
    shift = 0
    for digit in exponent.lstrip("+-"):
        shift = shift * 10 + int(digit)
        if shift > len(spelling) + 4:
            return None
    if exponent.startswith("-"):
        shift = -shift
    position = len(whole) - (len(coefficient) - len(digits)) + shift
    # JSONB omits leading coefficient zeros but retains scale to the right of the point.
    if not 1 <= position <= 4 or len(digits) > 4096 or len(digits.rstrip("0")) > position:
        return None
    return int(digits[:position].ljust(position, "0"))


def _google_summary_day(value):
    try:
        node = (
            json.loads(
                value,
                parse_int=_retained_date_number,
                parse_float=_retained_date_number,
                parse_constant=exact_operand,
            )
            if value is not None
            else None
        )
        day = parse_date(node)
    except (ValueError, RecursionError):
        return None
    return day.isoformat() if day is not None else None


def _register_google_summary_day(connection, _record):
    if isinstance(connection, (sqlite3.Connection, AsyncAdapt_aiosqlite_connection)):
        # Resolve the extractor at execution time so the work-count test can instrument it.
        connection.create_function(
            "google_summary_day", 1, lambda value: _google_summary_day(value), deterministic=True
        )


def _archive_civil_key(value):
    try:
        return value if date.fromisoformat(value).isoformat() == value else None
    except (TypeError, ValueError):
        return None


def _archive_gmt_instant(value):
    instant = parse_datetime(value)
    return (
        instant.astimezone(UTC).replace(tzinfo=None).isoformat(" ", timespec="microseconds")
        if instant
        else None
    )


def _archive_activity_end(start, explicit, value):
    from app.services.providers.garmin_normalize import _activity_end, _number

    if start is None:
        return None
    parsed_end = parse_datetime(explicit)
    result = _activity_end(
        datetime.fromisoformat(start),
        parsed_end.replace(tzinfo=None) if parsed_end is not None else None,
        _number(value),
    )
    return result.isoformat(" ", timespec="microseconds") if result else None


def _garmin_member_omitted(_node, key, _value, _root):
    return key in GARMIN_ACCOUNT_MEMBERS


def _retained_members(node, omit, *, root=True):
    if isinstance(node, dict):
        return {
            key: _retained_members(value, omit, root=False)
            for key, value in node.items()
            if not omit(node, key, value, root)
        }
    if isinstance(node, list):
        return [
            _retained_members(value, omit, root=False)
            for value in node
            if not omit(node, None, value, root)
        ]
    return node


def _archive_garmin_prepare(raw):
    body = json.loads(raw)
    permitted = _retained_members(body, _garmin_member_omitted)
    return json.dumps([permitted, permitted != body], ensure_ascii=False)


def _archive_fit_body_digest(kind, raw):
    """The PostgreSQL rule: a JSON string of strict base64 whose exact decoded size is at most
    MAX_FIT_BYTES, checked before decoding. The extracted text arrives as bytes: a string that
    is not ASCII (an unpaired surrogate decodes to bytes no codec accepts) is refused here
    instead of failing the conversion to text."""
    if kind != "text" or not isinstance(raw, bytes) or len(raw) % 4:
        return None
    try:
        body = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", body):
        return None
    if len(body) // 4 * 3 - (len(body) - len(body.rstrip("="))) > MAX_FIT_BYTES:
        return None
    try:
        return hashlib.sha256(base64.b64decode(body, validate=True)).hexdigest()
    except ValueError:
        return None


def _archive_garmin_activity_key(identifier):
    from app.services.providers.garmin_activity_identity import activity_key

    return activity_key({"activityId": identifier})


def _file_reference_names(node):
    if isinstance(node, dict):
        if node.get("tag") == "FileReference" and isinstance(node.get("path"), str):
            yield node["path"]
        for value in node.values():
            yield from _file_reference_names(value)
    elif isinstance(node, list):
        for value in node:
            yield from _file_reference_names(value)


class _ReferenceMatcher:
    def __init__(self, names):
        self.single = next(iter(names)) if len(names) == 1 else None
        self.edges = [{}]
        self.failure = [0]
        self.terminal = [False]
        if self.single is not None:
            return
        for name in names:
            state = 0
            for character in name:
                if character not in self.edges[state]:
                    self.edges[state][character] = len(self.edges)
                    self.edges.append({})
                    self.failure.append(0)
                    self.terminal.append(False)
                state = self.edges[state][character]
            self.terminal[state] = True
        pending = deque(self.edges[0].values())
        while pending:
            state = pending.popleft()
            for character, child in self.edges[state].items():
                fail = self._next(self.failure[state], character)
                self.failure[child] = fail
                self.terminal[child] |= self.terminal[fail]
                pending.append(child)

    def _next(self, state, character):
        while state and character not in self.edges[state]:
            state = self.failure[state]
        return self.edges[state].get(character, 0)

    def matches(self, value):
        if self.single is not None:
            return self.single in value
        if not self.edges[0]:
            return False
        state = 0
        for character in value:
            state = self._next(state, character)
            if self.terminal[state]:
                return True
        return False


def _reference_too_long(path):
    # More characters than bytes allowed is already too long; otherwise encode at most the
    # allowed number of characters to decide a multibyte boundary.
    if len(path) > APPLE_REFERENCE_BYTES:
        return True
    return len(path.encode("utf-8", "surrogatepass")) > APPLE_REFERENCE_BYTES


def _apple_references(body, kind):
    routes = body.get("routes") if kind == "workout" and isinstance(body, dict) else None
    references = (
        (value for value in routes if isinstance(value, str)) if isinstance(routes, list) else ()
    )
    route_paths = list(islice(references, APPLE_REFERENCE_OCCURRENCES + 1))
    paths = list(
        islice(chain(route_paths, _file_reference_names(body)), APPLE_REFERENCE_OCCURRENCES + 1)
    )
    if len(paths) > APPLE_REFERENCE_OCCURRENCES or any(map(_reference_too_long, paths)):
        return None, bool(route_paths)
    names = {
        name
        for path in paths
        for name in (path, path.replace(chr(92), "/").rsplit("/", 1)[-1])
        if name
    }
    return names, bool(route_paths)


def _archive_apple_name_conflict(raw, kind, native_type):
    names, _ = _apple_references(json.loads(raw), kind)
    if names is None:
        return True
    matcher = _ReferenceMatcher(names)
    return matcher.matches(kind) or matcher.matches(native_type)


def _archive_apple_prepare(raw, kind, native_type):
    body = json.loads(raw)
    names, routes = _apple_references(body, kind)
    if names is None:
        return '{"body":null,"filtered":false,"unsafe":true}'
    match = cache(_ReferenceMatcher(names).matches)
    unsafe = match(kind) or match(native_type)

    def omit(node, key, value, root):
        return (
            (root and routes and key == "routes")
            or (key == "path" and node.get("tag") == "FileReference")
            or (key is not None and match(key))
            or (isinstance(value, str) and match(value))
        )

    permitted = None if unsafe else _retained_members(body, omit)
    return json.dumps(
        {"body": permitted, "filtered": not unsafe and permitted != body, "unsafe": unsafe},
        ensure_ascii=False,
        allow_nan=False,
    )


def _archive_legacy_digest(body):
    try:
        normalized = json.dumps(
            json.loads(body),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(normalized.encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return None


def _archive_plugin_quantity(body):
    try:
        item = json.loads(body)
        if not isinstance(item, dict):
            return "null"

        def number(value):
            return type(value) is int or (type(value) is float and math.isfinite(value))

        payload = {}
        if number(item.get("value")):
            payload["value"] = item["value"]
        samples = item.get("samples")
        if isinstance(samples, list) and all(map(number, samples)):
            payload["samples"] = samples
        if payload and item.get("unit") in (
            "count",
            "bpm",
            "ms",
            "%",
            "kg",
            "cm",
            "m",
            "s",
            "kcal",
        ):
            payload["unit"] = item["unit"]
        return json.dumps(payload or None, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return "null"


class SQLite(PostgreSQL):
    value_block_size = 900

    def implementation(self, operation):
        from support.sqlite_operations import OPERATIONS, open_history_write

        implementation = OPERATIONS[f"{operation.__module__}.{operation.__name__}"]
        return _open_history_write if implementation is open_history_write else implementation

    def setup_scope(self, slots):
        return slots

    insert = staticmethod(insert)
    least = func.min
    greatest = func.max
    # JSON is stored as the text the writer produced.
    raw_json_respells_numbers = False

    def json_without_member(self, document, *path):
        return func.json_remove(document, "$." + ".".join(path), type_=document.type)

    def retained_text(self, column):
        # The stored bytes, decoded strictly per row by stored_body: an invalid byte makes that
        # body a mismatch, while every other column keeps the driver's own strict decoding.
        return cast(column, LargeBinary)

    def among(self, column, values: Sequence):
        return column.in_(list(values))

    def value_blocks(self, values: Sequence):
        # Old SQLite builds allow 999 parameters; reserve room for the data type.
        for offset in range(0, len(values), self.value_block_size):
            yield values[offset : offset + self.value_block_size]

    def attempt_scope(self, session: AsyncSession, attempts: int):
        # A savepoint's read snapshot cannot upgrade beside another SQLite writer.
        return 1, nullcontext

    async def begin_savepoint_write(self, session: AsyncSession) -> None:
        await self.plugin_borrowed_transaction(session)

    def unique_violation(self, error) -> bool:
        return getattr(error.orig, "sqlite_errorname", None) in {
            "SQLITE_CONSTRAINT_UNIQUE",
            "SQLITE_CONSTRAINT_PRIMARYKEY",
        }

    def insert_conflicted(self, error, table: str, unique_column: str) -> bool:
        return (
            getattr(error.orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_TRIGGER"
            and str(error.orig) == f"{table} keeps every record: conflicting insert refused"
        )

    @asynccontextmanager
    async def private_sql(self, session: AsyncSession):
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        # The driver logs bind arguments from its own worker, outside the task's context.
        worker = driver._thread.ident
        with suppress_private_sql(logging.getLogger("aiosqlite"), lambda row: row.thread == worker):
            async with super().private_sql(session):
                yield

    async def control(
        self, session: AsyncSession | AsyncConnection, statement, parameters=None
    ) -> None:
        pass

    @asynccontextmanager
    async def readonly(self, session: AsyncSession, *, repeatable: bool = False):
        # A standalone repeatable read has no broker connection scope around its SQL.
        async with self.plugin_connection_scope(session) if repeatable else nullcontext():
            connection = await session.connection()
            previous = (await connection.exec_driver_sql("PRAGMA query_only")).scalar_one()
            try:
                await connection.exec_driver_sql("PRAGMA query_only=ON")
                if repeatable:
                    await connection.exec_driver_sql("BEGIN")
                yield
            finally:
                await finish_plugin_cleanup(
                    _restore_readonly(connection, repeatable=repeatable, previous=previous)
                )

    async def archive_snapshot_time(self, session: AsyncSession) -> datetime:
        return datetime.now(UTC)

    def archive_relations(self, connection):
        return [(name, "r") for name in inspect(connection).get_table_names()]

    async def archive_relation_size(self, session: AsyncSession, table: str) -> int | None:
        return None

    def archive_text_bytes(self, column):
        return cast(cast(column, Text), LargeBinary)

    def archive_json_key(self, column, key: str):
        return func.json_type(column, f"$.{key}").is_not(None)

    def archive_json_member(self, column, key):
        members = func.json_each(column).table_valued("key", "value")
        return (
            select(literal(1))
            .select_from(members)
            .where(members.c.key == key)
            .correlate_except(members)
            .exists()
        )

    def _json_root_terms(self, column):
        root = func.json(cast(column, String), type_=String)
        return root, root.in_(("null", "{}", "[]", '""', "false"))

    def json_object_members(self, document):
        is_object = func.json_type(document) == "object"
        obj = case((is_object, document), else_="{}")
        members = func.json_each(obj).table_valued("key", "type", "value")
        spelling = case((members.c.type == "integer", cast(members.c.value, Text)))
        return is_object, members, spelling

    def archive_civil_key(self, value):
        return func.archive_civil_key(value)

    def archive_activity_interval(self, body, activity):
        start = func.archive_gmt_instant(body["startTimeGMT"].as_string())
        explicit = func.archive_gmt_instant(body["endTimeGMT"].as_string())
        duration = case(
            (
                func.json_type(body, "$.duration").in_(("text", "real", "integer")),
                body["duration"].as_string(),
            )
        )
        return start, func.archive_activity_end(start, explicit, duration), None

    def archive_order(self, column):
        return column.collate("BINARY")

    def archive_type(self, column, kind: str):
        return self.archive_order(column) == kind

    def archive_digest(self, value):
        return func.archive_sha256(value)

    def archive_digest_join(self, value, order):
        return func.group_concat(value, literal("")).aggregate_order_by(order)

    def google_summary_day(self, payload, source):
        return func.google_summary_day(payload.op("->")("date"), type_=Text)

    def archive_revision_text(self, column):
        return cast(column, Text)

    async def initialize_archive_revision(self, session):
        connection = await session.connection()
        if not connection.info.get("archive_sha256"):
            driver = (await connection.get_raw_connection()).driver_connection
            await driver.create_function(
                "archive_sha256",
                1,
                lambda value: hashlib.sha256(value.encode()).hexdigest(),
                deterministic=True,
            )
            for name, count, function in (
                ("archive_uuid_text", 1, _archive_uuid_text),
                ("archive_legacy_digest", 1, _archive_legacy_digest),
                ("archive_plugin_quantity", 1, _archive_plugin_quantity),
                ("archive_civil_key", 1, _archive_civil_key),
                ("archive_gmt_instant", 1, _archive_gmt_instant),
                ("archive_activity_end", 3, _archive_activity_end),
                ("archive_apple_prepare", 3, _archive_apple_prepare),
                ("archive_garmin_prepare", 1, _archive_garmin_prepare),
                ("archive_garmin_activity_key", 1, _archive_garmin_activity_key),
                ("archive_fit_body_digest", 2, _archive_fit_body_digest),
                ("archive_apple_name_conflict", 3, _archive_apple_name_conflict),
            ):
                await driver.create_function(name, count, function, deterministic=True)
            connection.info["archive_sha256"] = True

    def archive_attach_events(self, versions, events, names):
        # SQLite plans the one-pass forms of this large statement slowly. The test engine
        # looks the newest event up per version instead (the definition the one-pass
        # PostgreSQL ranking implements); both engines must agree on every winner.
        from app.models.plugin_archive import PluginObservation

        o = PluginObservation.__table__.c
        other = versions.alias("p11_event_versions")
        # One equality lookup per link kind: an OR of the two links can only use an index
        # on the owner, so each version would read every observation of its plugin.
        links = (
            (other.c.legacy.is_(False), o.record_id == other.c.id),
            (
                other.c.legacy.is_(True),
                o.legacy_record_id == other.c.id,
                o.legacy_record_type == "record",
            ),
        )
        candidates = union_all(
            *(
                select(o.id, o.created_at)
                .select_from(
                    other.join(
                        PluginObservation.__table__, and_(o.plugin_id == other.c.plugin_id, *link)
                    )
                )
                .where(
                    *(other.c[name] == versions.c[name] for name in names),
                    other.c.verified,
                    o.event.in_(("source_deleted", "source_returned")),
                )
                .correlate(versions)
                for link in links
            )
        ).subquery("p11_event_candidates")
        event = (
            select(candidates.c.id)
            .order_by(candidates.c.created_at.desc(), self.archive_order(candidates.c.id).desc())
            .limit(1)
            .scalar_subquery()
        )
        return select(versions, event.label("event_id")).subquery("p11_plugin_ranked_versions")

    def archive_label_code(self, pairs, label):
        # The test engine materializes the bound map for each use; its automatic index answers
        # each row's lookup, so no row reparses the map.
        codes = select(pairs.c.raw, pairs.c.code).cte().prefix_with("MATERIALIZED")
        return select(codes.c.code).where(codes.c.raw == label).scalar_subquery()

    def archive_fact_relation(self, encoded, fields):
        from string import ascii_lowercase

        records = func.json_each(cast(archive_fact_parameter(encoded), Text)).table_valued("value")
        return select(
            *(
                cast(func.json_extract(records.c.value, f"$.{key}"), kind()).label(name)
                for key, (name, kind) in zip(ascii_lowercase, fields, strict=False)
            )
        )

    def archive_separator(self, text_value, separator):
        return func.instr(text_value, separator)

    def archive_object(self, **fields):
        return func.json_object(*(item for pair in fields.items() for item in pair))

    def archive_decimal(self, column):
        scale = column.type.scale
        zero = f"{0:.{scale}f}"
        value = func.printf(f"%.{scale}f", column)
        return case(
            (column.is_(None), None),
            (value == "-" + zero, zero),
            else_=value,
        )

    def archive_sample_metrics(self, metrics):
        sample = metrics.op("->")("$.sample")
        return func.json(
            case(
                (
                    func.json_type(metrics, "$.sample").in_(("true", "false")),
                    func.json_object("sample", func.json(sample)),
                ),
                else_="{}",
            )
        )

    def archive_uuid(self, value):
        return type_coerce(func.replace(value, "-", ""), Uuid())

    def archive_uuid_text(self, value):
        return func.archive_uuid_text(value, type_=Text)

    def archive_json_null(self):
        return literal("null")

    def archive_plugin_quantity(self, body):
        return func.archive_plugin_quantity(body)

    def archive_legacy_hashes(self, candidates):
        rows = candidates.subquery()
        # A JSON column keeps NUMERIC affinity here: a top-level number arrives as INTEGER or
        # REAL, which the decoder refuses, so hand it the stored text.
        digest = func.archive_legacy_digest(cast(rows.c.body, Text))
        return select(rows.c.id, digest.label("digest")).subquery()

    def archive_apple_name_conflict(self, body, kind, native_type):
        return func.archive_apple_name_conflict(body, kind, native_type)

    def archive_apple_admission(self, candidate):
        c = candidate.subquery().c
        archive = (
            select(
                c.body,
                case(
                    (c.channel == "export", func.archive_apple_prepare(c.body, c.kind, c.type))
                ).label("prepared"),
            )
            .cte("apple_permitted_body", nesting=True)
            .prefix_with("MATERIALIZED")
        )
        prepared = archive.c.prepared
        return select(
            case((prepared.is_not(None), prepared.op("->")("$.body")), else_=archive.c.body).label(
                "raw_json"
            ),
            func.coalesce(func.json_extract(prepared, "$.filtered"), 0).label("apple_filtered"),
            func.coalesce(func.json_extract(prepared, "$.unsafe"), 0).label("apple_unsafe"),
        )

    async def archive_canonical_bytes(self, session, admitted, offset, length):
        return await project_archive_json(
            session, admitted, _ARCHIVE_FRAGMENTS, self.archive_order, offset, length
        )

    def archive_garmin_admission(self, candidate):
        body = candidate.subquery().c.raw_json
        prepared = (
            select(func.archive_garmin_prepare(body).label("value"))
            .cte("garmin_permitted_body", nesting=True)
            .prefix_with("MATERIALIZED")
        )
        return select(
            prepared.c.value.op("->")("$[0]").label("raw_json"),
            func.json_extract(prepared.c.value, "$[1]").label("garmin_filtered"),
        )

    def archive_fit_device_name(self, column):
        path = "$." + ".".join(FIT_DEVICE_NAME)
        return case((func.json_type(column, path) == "text", func.json_extract(column, path)))

    def archive_fit_body_text(self, column):
        return func.json_extract(column, f"$.{FIT_FILE.json_key}.body")

    def archive_fit_body_digest(self, column):
        path = f"$.{FIT_FILE.json_key}.body"
        return func.archive_fit_body_digest(
            func.json_type(column, path), cast(func.json_extract(column, path), LargeBinary)
        )

    def archive_fit_device_admission(self, candidate, label):
        body = candidate.subquery().c.raw_json
        path = "$." + ".".join(FIT_DEVICE_NAME)
        named = func.coalesce(func.json_type(body, path) == "text", False)
        if label is None:
            return select(body.label("raw_json")).where(~named)
        return select(
            case((named, func.json_set(body, path, label)), else_=body).label("raw_json"),
            named.label("fit_filtered"),
        )

    def archive_garmin_activity_key(self, identifier):
        return func.archive_garmin_activity_key(identifier)

    def archive_scalar(self, column, path: tuple[str, ...]):
        value = cast(column.op("->")("$." + ".".join(path)), Text)
        return case((func.length(cast(value, LargeBinary)) <= 128, value))

    @asynccontextmanager
    async def plugin_connection_scope(self, session: AsyncSession):
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        engine = connection.sync_connection.engine

        def preserve_memory_database(context):
            if context.connection is connection.sync_connection and isinstance(
                context.original_exception, asyncio.CancelledError
            ):
                # The driver queues rollback after the cancelled call on its own thread.
                # Invalidating the sole in-memory connection would erase the whole fixture.
                await_only(driver.interrupt())
                context.is_disconnect = False

        event.listen(engine, "handle_error", preserve_memory_database)
        try:
            yield
        finally:
            event.remove(engine, "handle_error", preserve_memory_database)

    def plugin_port_limits(self, engine, deadline: float):
        return nullcontext()

    def plugin_sql_options(self) -> dict[str, Any]:
        return {"stream_results": True, "max_row_buffer": 16}

    def plugin_connection_write_marker(self, connection) -> int:
        return connection.scalar(text("SELECT total_changes()"))

    async def plugin_borrowed_transaction(self, session: AsyncSession) -> None:
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        if not driver.in_transaction:
            await connection.exec_driver_sql("BEGIN")

    async def plugin_transaction_limits(
        self, session: AsyncSession, deadline: float, *, initial: bool = False
    ) -> None:
        await self.plugin_borrowed_transaction(session)

    @asynccontextmanager
    async def plugin_borrowed_limits(self, session: AsyncSession, deadline: float):
        yield

    @asynccontextmanager
    async def plugin_sql_scope(self, session: AsyncSession, deadline: float | None):
        connection = await session.connection()
        driver = (await connection.get_raw_connection()).driver_connection
        # aiosqlite has no public setlimit method. Change the native connection on its own thread.
        native = driver._conn
        category = sqlite3.SQLITE_LIMIT_LENGTH
        previous = await driver._execute(native.setlimit, category, SQL_BYTES + 4096)
        stop = (
            None if deadline is None else monotonic() + deadline - asyncio.get_running_loop().time()
        )
        try:
            if stop is not None:
                await driver.set_progress_handler(lambda: int(monotonic() >= stop), 1000)
            try:
                yield
            except asyncio.CancelledError:
                await driver.interrupt()
                raise
        finally:
            if stop is not None:
                await driver.set_progress_handler(None, 0)
            await driver._execute(native.setlimit, category, previous)

    def plugin_sql_error(self, error: BaseException) -> str:
        return {
            sqlite3.SQLITE_TOOBIG: "sql_result_budget",
            sqlite3.SQLITE_READONLY: "transaction_readonly",
            sqlite3.SQLITE_INTERRUPT: "transaction_timeout",
            sqlite3.SQLITE_BUSY: "transaction_busy",
        }.get(
            getattr(getattr(error, "orig", error), "sqlite_errorcode", None), "sql_execution_failed"
        )

    async def clock(self, session: AsyncSession) -> datetime:
        return datetime.now(UTC)

    async def read_revision(self, session: AsyncSession) -> tuple[object, ...] | None:
        connection = await session.connection()
        raw = (await connection.get_raw_connection()).driver_connection
        # total_changes does not rewind on rollback. Never publish uncommitted data.
        if raw.in_transaction:
            return None
        identity = connection.info.setdefault("history_cache_identity", object())
        version, changes = (
            await session.execute(
                text("SELECT data_version, total_changes() FROM pragma_data_version")
            )
        ).one()
        # data_version detects other connections; total_changes detects this one.
        return (identity, version, changes)

    async def credential_lock(self, session: AsyncSession, namespace: int) -> None:
        await session.execute(text("BEGIN IMMEDIATE"))

    def concurrency(self, requested: int) -> int:
        # In-memory tests share a connection; transactions must not interleave on it.
        return 1

    def pool_options(self, concurrency: int, garmin: bool, *, url) -> dict[str, Any]:
        if url.database in (None, "", ":memory:"):
            return {}
        return super().pool_options(concurrency, garmin, url=url)


async def _restore_readonly(connection: AsyncConnection, *, repeatable: bool, previous: int):
    try:
        if repeatable:
            driver = (await connection.get_raw_connection()).driver_connection
            # The queued BEGIN may have run even when its await was cancelled.
            await driver.rollback()
    finally:
        if not previous:
            await connection.exec_driver_sql("PRAGMA query_only=OFF")


async def _open_history_write(session, plugin_id, owner_key):
    from support.sqlite_operations import _restore_history_timeout, open_history_write

    connection = await session.connection()
    pool = connection.engine.pool
    # A recreated pool retains event registry entries keyed by the old pool's
    # id. Check the actual dispatch before the operation changes busy_timeout.
    if _restore_history_timeout not in pool.dispatch.reset:
        event.listen(pool, "reset", _restore_history_timeout)
    await open_history_write(session, plugin_id, owner_key)


def install() -> None:
    from support.sqlite_guards import install as install_schema

    install_schema()
    if not event.contains(Pool, "connect", _register_google_summary_day):
        event.listen(Pool, "connect", _register_google_summary_day)
    DATABASES["sqlite"] = SQLite()
