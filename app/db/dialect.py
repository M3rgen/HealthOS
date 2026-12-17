"""Database operations. Production rejects sqlite; tests register their own adapter.

Keep backend selection here, rather than teaching archive and application services about
test-only SQL, parameter limits, pool or transaction restrictions.
"""

import asyncio
import logging
import re
import sys
import unicodedata
from collections.abc import Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import cache, wraps
from inspect import signature
from typing import Any
from typing import cast as type_cast

from asyncpg import InterfaceError, PostgresError
from sqlalchemy import (
    JSON,
    BigInteger,
    ColumnElement,
    Date,
    DateTime,
    Integer,
    LargeBinary,
    Numeric,
    Select,
    SQLColumnExpression,
    String,
    Text,
    Uuid,
    and_,
    any_,
    bindparam,
    case,
    cast,
    column,
    event,
    false,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    text,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY, DOUBLE_PRECISION, JSONB, insert
from sqlalchemy.dialects.postgresql.asyncpg import (
    AsyncAdapt_asyncpg_ss_cursor,
    PGDialect_asyncpg,
    PGExecutionContext_asyncpg,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.log import InstanceLogger
from sqlalchemy.orm import InstrumentedAttribute, Session, SessionTransaction
from sqlalchemy.sql.selectable import FromClause
from sqlalchemy.util.concurrency import await_only

from app.core.fit import FIT_DEVICE_NAME, FIT_FILE, MAX_FIT_BYTES
from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_sql_result import SQL_ROWS, SqlError
from app.core.sqlstate import UNIQUE_VIOLATION, sqlstate
from app.db.archive_ownership import archive_fact_parameter
from app.db.archive_projection import (
    POSTGRES_APPLE_FRAGMENTS,
    POSTGRES_APPLE_REFERENCES,
    POSTGRES_FRAGMENTS,
    POSTGRES_GARMIN_FRAGMENTS,
    POSTGRES_LEGACY_DIGESTS,
    POSTGRES_PLUGIN_FRAGMENTS,
    archive_fit_scalars,
    archive_population_digest,
    project_archive_json,
)
from app.db.postgres import CREDENTIAL_LOCK_KEY

_PLUGIN_LIMITS = (("statement_timeout", 30_000), ("lock_timeout", 2_000))
_ARCHIVE_PORTAL_CLOSE_TIMEOUT = 1
_private_sql = ContextVar("private_sql", default=False)
_archive_connection: ContextVar[Connection | None] = ContextVar("archive_connection", default=None)


@cache
def _archive_decimal_alphabet() -> tuple[str, str]:
    pairs = [
        (character, str(digit))
        for character in map(chr, range(128, sys.maxunicode + 1))
        if (digit := unicodedata.decimal(character, None)) is not None
    ]
    return "".join(character for character, _ in pairs), "".join(digit for _, digit in pairs)


@contextmanager
def suppress_private_sql(logger: logging.Logger, blocked: Callable[[logging.LogRecord], bool]):
    def allow(record: logging.LogRecord) -> bool:
        return not blocked(record)

    logger.addFilter(allow)
    try:
        yield
    finally:
        logger.removeFilter(allow)


class PostgreSQL:
    """The supported runtime database and its transaction-local controls."""

    def implementation(self, operation: Callable) -> Callable:
        """PostgreSQL operations run unchanged; test adapters supply explicit alternatives."""
        return operation

    def setup_scope(self, slots):
        return None

    insert = staticmethod(insert)
    least = func.least
    greatest = func.greatest
    # jsonb keeps numbers as values: -0.0 reads back as 0.0, 1e+16 as 10000000000000000.
    raw_json_respells_numbers = True

    def retained_text(self, column: SQLColumnExpression[Any]) -> ColumnElement:
        """A retained JSON body as the text a digest check reads (app/core/jsonb.stored_body)."""
        return cast(column, Text)

    def json_without_member(self, document: SQLColumnExpression, *path: str) -> ColumnElement:
        return document.op("#-", return_type=JSONB)(literal(list(path), ARRAY(Text)))

    def json_object_members(self, document: SQLColumnExpression):
        """Root shape, a guarded member relation, and each member's exact JSON text."""
        is_object = func.json_typeof(document) == "object"
        obj = case((is_object, document), else_=literal_column("'{}'"))
        members = func.json_each(obj).table_valued("key", "value")
        return is_object, members, cast(members.c.value, Text)

    def among(self, column, values: Sequence):
        return column == any_(bindparam(None, list(values), type_=ARRAY(column.type)))

    def value_blocks(self, values: Sequence):
        if values:
            yield values

    def attempt_scope(self, session: AsyncSession, attempts: int):
        return attempts, session.begin_nested

    async def begin_savepoint_write(self, session: AsyncSession) -> None:
        """Ensure the first savepoint belongs to the caller's transaction."""

    def unique_violation(self, error: IntegrityError) -> bool:
        """Whether an integrity error is a unique key violation (not a CHECK, NOT NULL or
        foreign key one)."""
        return sqlstate(error) == UNIQUE_VIOLATION

    def insert_conflicted(self, error: IntegrityError, table: str, unique_column: str) -> bool:
        return sqlstate(error) == UNIQUE_VIOLATION and getattr(
            error.driver_exception, "constraint_name", None
        ) in {f"pk_{table}", f"uq_{table}_{unique_column}"}

    @asynccontextmanager
    async def private_sql(self, session: AsyncSession):
        connection = await session.connection()
        logger = connection.engine.sync_engine.logger
        if isinstance(logger, InstanceLogger):
            logger = logger.logger
        token = _private_sql.set(True)
        try:
            with suppress_private_sql(logger, lambda _: _private_sql.get()):
                yield
        finally:
            _private_sql.reset(token)

    async def control(
        self, session: AsyncSession | AsyncConnection, statement, parameters=None
    ) -> None:
        """Apply PostgreSQL transaction settings or refresh planner statistics."""
        await session.execute(statement, parameters)

    @asynccontextmanager
    async def readonly(self, session: AsyncSession, *, repeatable: bool = False):
        isolation = " ISOLATION LEVEL REPEATABLE READ," if repeatable else ""
        await session.execute(text(f"SET TRANSACTION{isolation} READ ONLY"))
        yield

    async def stream_one(self, session: AsyncSession, statement: Select):
        return await session.stream(
            statement, execution_options={"yield_per": 1, "single_row_stream": True}
        )

    @asynccontextmanager
    async def archive_streams(self, session: AsyncSession):
        connection = await session.connection()
        token = _archive_connection.set(connection.sync_connection)
        try:
            yield
        finally:
            _archive_connection.reset(token)

    async def archive_snapshot_time(self, session: AsyncSession) -> datetime:
        await session.execute(text("SET LOCAL search_path TO public, pg_temp"))
        return (await session.execute(text("SELECT transaction_timestamp()"))).scalar_one()

    def archive_relations(self, connection: Connection) -> list[tuple[str, str]]:
        return [
            (name, kind)
            for name, kind in connection.execute(
                text(
                    "SELECT c.relname, c.relkind FROM pg_catalog.pg_class AS c "
                    "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'f')"
                )
            )
        ]

    def archive_database_info(self, session: AsyncSession) -> tuple[str, str]:
        dialect = session.get_bind().dialect
        version = ".".join(map(str, dialect.server_version_info or ()))
        return dialect.name, version or "unknown"

    async def archive_relation_size(self, session: AsyncSession, table: str) -> int | None:
        return await session.scalar(
            text("SELECT pg_total_relation_size(CAST(:name AS regclass))"),
            {"name": f"public.{table}"},
        )

    def archive_text_bytes(self, column: ColumnElement[Any]):
        return func.convert_to(cast(column, Text), literal_column("'UTF8'"))

    def archive_json_key(self, column: ColumnElement[Any], key: str):
        return cast(column, JSONB).has_key(key)

    def archive_json_member(
        self, column: ColumnElement | InstrumentedAttribute, key: ColumnElement[str]
    ):
        obj = cast(column, JSONB)
        return func.coalesce(and_(func.jsonb_typeof(obj) == "object", obj.has_key(key)), false())

    def _json_root_terms(self, column: SQLColumnExpression[Any]):
        return cast(column, String), column.in_([JSON.NULL, {}, [], "", False])

    def json_root_truth(self, column: SQLColumnExpression[Any]):
        """Return boolean markers or a numeric token for whole-record truthiness."""
        root, empty = self._json_root_terms(column)
        return case(
            (column.is_(None) | empty, "false"),
            (func.substr(root, 1, 1).in_(tuple("-0123456789")), root),
            else_="true",
        )

    def archive_civil_key(self, value: InstrumentedAttribute[str]):
        valid = value.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        return case((and_(valid, func.pg_input_is_valid(value, "date")), value))

    def archive_iso_date(self, value: ColumnElement[str]):
        compact = func.replace(value, "-", "")
        week = func.regexp_match(compact, r"^([0-9]{4})W([0-9]{2})([1-7])?$", type_=ARRAY(Text))
        year = cast(week[1], Integer)
        week_number = cast(week[2], Integer)
        weekday = cast(func.coalesce(week[3], "1"), Integer)
        jan4 = case((year.between(1, 9999), func.make_date(year, 1, 4)))
        ordinal = (week_number - 1) * 7 + weekday - cast(func.extract("isodow", jan4), Integer)
        monday_based = type_cast(Any, jan4) + ordinal
        civil = case(
            (
                compact.regexp_match(r"^[0-9]{8}$"),
                func.substr(compact, 1, 4)
                + "-"
                + func.substr(compact, 5, 2)
                + "-"
                + func.substr(compact, 7, 2),
            ),
            (
                and_(
                    func.extract("isoyear", monday_based) == year,
                    func.extract("week", monday_based) == week_number,
                ),
                func.to_char(cast(monday_based, Date), literal_column("'YYYY-MM-DD'")),
            ),
        )
        return civil

    def _google_date_part(self, document: ColumnElement, name: str):
        item = document.op("->")(name)
        spelling = cast(document.op("->>")(name), Text)
        alphabet, digits = _archive_decimal_alphabet()
        # int() accepts ASCII whitespace and the whitespace of non-ASCII digits'
        # Unicode normalization path. ASCII U+001C through U+001F are excluded.
        spaces = " \t\n\v\f\r" + "".join(
            chr(code) for code in range(128, 0x3100) if chr(code).isspace()
        )
        normalized = func.btrim(func.translate(spelling, alphabet, digits), spaces)
        unsigned = func.replace(func.ltrim(normalized, "+"), "_", "")
        integer = func.ltrim(unsigned, "0")
        string_limit = sys.get_int_max_str_digits()
        fits_string = func.length(unsigned) <= string_limit if string_limit else literal(True)
        # JSONB prints retained numbers without the original exponent spelling.
        # For positive civil components the retained digits form the coefficient.
        coefficient = func.replace(spelling, ".", "")
        numeric = case(
            (
                and_(func.jsonb_typeof(item) == "number", func.length(coefficient) <= 4096),
                cast(spelling, Numeric),
            ),
        )
        within_year = numeric.between(
            literal(Decimal("0.5"), Numeric), literal(Decimal("9999.5"), Numeric)
        )
        binary = case(
            (and_(within_year, numeric == func.trunc(numeric)), cast(numeric, DOUBLE_PRECISION))
        )
        return case(
            (
                and_(
                    func.jsonb_typeof(item) == "string",
                    normalized.regexp_match(r"^[+]?[0-9](_?[0-9])*$"),
                    fits_string,
                    integer.regexp_match(r"^[0-9]{1,4}$"),
                ),
                cast(integer, Integer),
            ),
            else_=cast(binary, Integer),
        )

    def google_summary_day(self, payload: ColumnElement, source: FromClause) -> ColumnElement:
        # Keep the JSON extraction and component validation at one evaluation per row.
        value = select(payload.label("payload")).correlate(source).offset(0).lateral()
        node = (
            select(
                value.c.payload.op("->")("date").label("member"),
                cast(value.c.payload.op("->>")("date"), Text).label("spelling"),
            )
            .correlate(value)
            .offset(0)
            .lateral()
        )
        parts = (
            select(
                *(
                    self._google_date_part(node.c.member, name).label(name)
                    for name in ("year", "month", "day")
                )
            )
            .correlate(node)
            .offset(0)
            .lateral()
        )
        year, month, day = parts.c.year, parts.c.month, parts.c.day
        assembled = (
            func.lpad(cast(year, Text), 4, "0")
            + "-"
            + func.lpad(cast(month, Text), 2, "0")
            + "-"
            + func.lpad(cast(day, Text), 2, "0")
        )
        iso = (
            r"^([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}|"
            r"[0-9]{4}-W[0-9]{2}(-[1-7])?|[0-9]{4}W[0-9]{2}[1-7]?)$"
        )
        decoded = case(
            (
                node.c.spelling.regexp_match(iso) & (func.jsonb_typeof(node.c.member) == "string"),
                self.archive_iso_date(node.c.spelling),
            ),
            (and_(month.between(1, 12), day.between(1, 31)), assembled),
        )
        key = select(decoded.label("day")).correlate(node, parts).offset(0).lateral()
        civil = key.c.day
        return (
            select(
                case(
                    (
                        civil.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
                        & func.pg_input_is_valid(civil, "date"),
                        civil,
                    )
                )
            )
            .select_from(
                value.join(node, literal(True))
                .join(parts, func.jsonb_typeof(node.c.member) == "object", isouter=True)
                .join(key, literal(True))
            )
            .correlate(source)
            .scalar_subquery()
        )

    def archive_gmt_instant(self, body: InstrumentedAttribute, name: str):
        raw = body[name].as_string()
        value = func.replace(raw, "Z", "+00:00")
        date_pattern = (
            r"^([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}|"
            r"[0-9]{4}-W[0-9]{2}(-[1-7])?|[0-9]{4}W[0-9]{2}[1-7]?)"
        )
        clock_pattern = (
            r"(.([0-9]{2}(?::[0-9]{2}(?::[0-9]{2})?|[0-9]{2}([0-9]{2})?)?"
            r"(?:[.,][0-9]+)?)([ .,]?[+-].+)?)?$"
        )
        decoded = (
            select(
                func.regexp_match(value, date_pattern + clock_pattern, type_=ARRAY(Text)).label(
                    "parts"
                ),
                func.jsonb_typeof(body[name]).label("json_type"),
            )
            .correlate(body.class_)
            # Unflattened, the match runs once; flattened, once per reference to its parts.
            .offset(0)
            .lateral()
        )
        parts = decoded.c.parts
        clock = self.archive_iso_clock(parts[4])
        civil = self.archive_iso_date(parts[1])
        separator = func.substr(parts[6], 1, 1).in_((" ", ".", ","))
        offset = case((separator, func.substr(parts[6], 2)), else_=parts[6])
        fields = (
            select(
                (civil + " " + func.coalesce(clock, "00:00:00")).label("wall"),
                self.archive_iso_offset(offset).label("offset"),
            )
            .select_from(decoded)
            .where(decoded.c.json_type == "string", or_(parts[4].is_(None), clock.is_not(None)))
            .where(or_(parts[6].is_(None), ~separator, ~parts[4].regexp_match(r"[.,]")))
            .lateral()
        )
        utc = func.timezone(
            literal_column("'UTC'"),
            case(
                (
                    func.pg_input_is_valid(fields.c.wall, "timestamp without time zone"),
                    cast(fields.c.wall, DateTime(timezone=False)),
                )
            ),
        )
        converted = select((utc - fields.c.offset).label("instant")).select_from(fields).lateral()
        instant = converted.c.instant
        return (
            select(instant)
            .select_from(converted)
            .where(
                instant >= literal_column("TIMESTAMPTZ '0001-01-01 00:00:00+00'"),
                instant <= literal_column("TIMESTAMPTZ '9999-12-31 23:59:59.999999+00'"),
            )
            .scalar_subquery()
        )

    def archive_iso_clock(self, value: ColumnElement[str]):
        parts = func.regexp_match(
            func.replace(value, ":", ""),
            r"^([01][0-9]|2[0-3])([0-5][0-9])?([0-5][0-9])?(?:[.,]([0-9]+))?$",
            type_=ARRAY(Text),
        )
        seconds = func.coalesce(parts[3], "00")
        fraction = func.coalesce(func.substr(parts[4], 1, 6), "0")
        return parts[1] + ":" + func.coalesce(parts[2], "00") + ":" + seconds + "." + fraction

    def archive_iso_offset(self, value: ColumnElement[str]):
        digits = func.substr(value, 2)
        valid_shape = digits.regexp_match(
            r"^[0-9]{2}(?::[0-9]{2}(?::[0-9]{2})?|[0-9]{2}([0-9]{2})?)?(?:[.,][0-9]+)?$"
        )
        parts = func.regexp_match(
            func.replace(digits, ":", ""),
            r"^([0-9]{2})([0-9]{2})?([0-9]{2})?(?:[.,]([0-9]+))?$",
            type_=ARRAY(Text),
        )
        whole = (
            cast(parts[1], Numeric) * 3600
            + cast(func.coalesce(parts[2], "0"), Numeric) * 60
            + cast(func.coalesce(parts[3], "0"), Numeric)
        )
        fraction = cast("0." + func.coalesce(func.substr(parts[4], 1, 6), "0"), Numeric)
        signed = case((func.substr(value, 1, 1) == "-", -1), else_=1)
        seconds = case(
            (or_(value.is_(None), and_(valid_shape, whole == 0)), 0),
            (and_(valid_shape, whole + fraction < 86_400), signed * (whole + fraction)),
        )
        return func.make_interval(0, 0, 0, 0, 0, 0, seconds)

    def archive_activity_duration(self, body: InstrumentedAttribute):
        text_value = func.replace(body["duration"].as_string(), "_", "")
        text_value = func.translate(text_value, *_archive_decimal_alphabet())
        decoded = (
            select(text_value.label("value"))
            .correlate(body.class_)
            # Unflattened, the member is extracted and normalized once; flattened, once per
            # reference in the validity checks and the conversion below.
            .offset(0)
            .lateral()
        )
        value = decoded.c.value
        parsed = case(
            (
                and_(
                    value.regexp_match(
                        r"^[[:space:]]*[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)"
                        r"([eE][+-]?[0-9]+)?[[:space:]]*$"
                    ),
                    func.pg_input_is_valid(value, "numeric"),
                ),
                cast(value, Numeric),
            )
        )
        return select(parsed).select_from(decoded).scalar_subquery()

    def archive_rounded_microseconds(self, seconds: ColumnElement):
        binary = cast(seconds, DOUBLE_PRECISION)
        whole = func.floor(binary)
        remainder = (binary - whole) * literal(1_000_000.0, DOUBLE_PRECISION)
        return case(
            (
                and_(seconds > 0, seconds < literal_column("0.0000005", Numeric)),
                literal(0, BigInteger),
            ),
            (
                and_(seconds > 0, seconds <= 315_537_897_600),
                cast(whole, BigInteger) * 1_000_000 + cast(func.round(remainder), BigInteger),
            ),
        )

    def archive_microseconds_interval(self, value: ColumnElement):
        hour = literal_column("3600000000", BigInteger)
        hours = cast(value // hour, Integer)
        seconds = cast(value % hour, DOUBLE_PRECISION) / literal(1_000_000.0, DOUBLE_PRECISION)
        return func.make_interval(0, 0, 0, 0, hours, 0, seconds)

    def archive_attach_events(self, versions: FromClause, events: FromClause, names: tuple):
        """Each version with its event, sorted into the same partitions instead of joined.

        The event rows (at most one per partition) and the versions are ranked together, so
        the attachment is one sort; a join here meets misestimated outer rows and loops.
        """
        rows = union_all(
            select(versions, null().label("event_id"), literal(False).label("is_event")),
            select(
                *(
                    events.c[column.name] if column.name in names else null().label(column.name)
                    for column in versions.c
                ),
                events.c.event_id,
                literal(True).label("is_event"),
            ),
        ).subquery()
        carried = select(
            *(rows.c[column.name] for column in versions.c),
            func.max(rows.c.event_id)
            .over(partition_by=tuple(rows.c[name] for name in names))
            .label("event_id"),
            rows.c.is_event,
        ).subquery()
        return (
            select(*(carried.c[column.name] for column in versions.c), carried.c.event_id)
            .where(carried.c.is_event.is_(False))
            .subquery("p11_plugin_ranked_versions")
        )

    def archive_activity_interval(self, body: InstrumentedAttribute, activity: ColumnElement[bool]):
        moments = (
            select(
                self.archive_gmt_instant(body, "startTimeGMT").label("start"),
                self.archive_gmt_instant(body, "endTimeGMT").label("explicit"),
                self.archive_activity_duration(body).label("seconds"),
            )
            .where(activity)
            .correlate(body.class_)
            # OFFSET 0 keeps the subquery from being flattened, so each instant is parsed
            # once per activity instead of once per reference below.
            .offset(0)
            .lateral()
        )
        timed = select(
            moments.c.start,
            moments.c.explicit,
            self.archive_rounded_microseconds(moments.c.seconds).label("elapsed"),
        ).lateral()
        start, explicit, elapsed = timed.c.start, timed.c.explicit, timed.c.elapsed
        # Bound UTC epoch before the datetime addition so malformed inputs cannot abort a page.
        end_epoch = func.extract("epoch", start) * 1_000_000 + elapsed
        fallback = case(
            (
                end_epoch.between(
                    literal_column("-62135596800000000"), literal_column("253402300799999999")
                ),
                start + self.archive_microseconds_interval(elapsed),
            )
        )
        result = (
            select(
                start.label("start"),
                case((explicit > start, explicit), else_=fallback).label("end"),
            )
            .select_from(timed)
            .lateral()
        )
        return result.c.start, result.c.end, result

    def archive_order(self, column: ColumnElement | InstrumentedAttribute):
        return column.collate("C")

    def archive_type(self, column: InstrumentedAttribute[str] | ColumnElement[str], kind: str):
        # PostgreSQL text cannot contain a NUL, so this exact filter has no matches.
        # Equality under the column's deterministic collation can use its existing index.
        return false() if "\0" in kind else column == kind

    def archive_digest(self, value: ColumnElement):
        return func.encode(func.sha256(self.archive_text_bytes(value)), "hex")

    def archive_digest_join(self, value: ColumnElement, order: ColumnElement):
        return func.string_agg(value, literal("")).aggregate_order_by(order)

    def archive_revision_text(self, column: ColumnElement):
        if isinstance(column.type, DateTime):
            return func.to_char(
                func.timezone(literal_column("'UTC'"), column),
                literal_column("'YYYY-MM-DD HH24:MI:SS.US'"),
            )
        return cast(column, Text)

    async def initialize_archive_revision(self, session: AsyncSession) -> None:
        pass

    def archive_label_code(self, pairs: FromClause, label: ColumnElement) -> ColumnElement:
        """The code a bound (raw, code) map gives ``label``.

        Each use aggregates the map into a jsonb object in an uncorrelated subquery, so it is
        built once for that use, not once per row, and each row looks its label up in it. No
        plan then reparses the bound JSON value once per winner, as a join with the map may do.
        A statement can still build the object more than once (one per use)."""
        codes = select(func.jsonb_object_agg(pairs.c.raw, pairs.c.code)).scalar_subquery()
        return func.jsonb_object_field_text(codes, label)

    def archive_fact_relation(self, encoded: bytes, fields: tuple):
        from string import ascii_lowercase

        names = tuple(zip(ascii_lowercase, fields, strict=False))
        records = (
            func.jsonb_to_recordset(
                cast(
                    func.convert_from(archive_fact_parameter(encoded), literal_column("'UTF8'")),
                    JSONB,
                )
            )
            .table_valued(*(column(key, kind()) for key, (_, kind) in names))
            .render_derived(with_types=True)
        )
        return select(*(records.c[key].label(name) for key, (name, _) in names))

    def archive_separator(self, text_value: ColumnElement[str], separator: str):
        return func.strpos(text_value, separator)

    async def archive_revision(self, session: AsyncSession, selection: Select) -> tuple[str, int]:
        await self.initialize_archive_revision(session)
        return await archive_population_digest(session, selection, self)

    def archive_object(self, **fields: ColumnElement):
        return func.jsonb_build_object(
            *(item for pair in fields.items() for item in pair), type_=JSONB
        )

    def archive_decimal(self, column: ColumnElement):
        return cast(column, Text)

    def archive_sample_metrics(self, metrics: ColumnElement):
        sample = func.json_extract_path(cast(metrics, JSON), "sample", type_=JSON)
        return case(
            (func.json_typeof(sample) == "boolean", self.archive_object(sample=sample)),
            else_=self.archive_object(),
        )

    def archive_uuid(self, value: ColumnElement):
        return cast(value, Uuid())

    def archive_uuid_text(self, value: ColumnElement | InstrumentedAttribute):
        return func.lower(cast(value, Text), type_=Text)

    def archive_json_null(self):
        return cast(literal("null"), JSON)

    def archive_plugin_number(self, atom: ColumnElement):
        spelling = cast(atom, Text)
        return and_(
            func.json_typeof(atom) == "number",
            or_(
                spelling.regexp_match(r"^-?[0-9]+$"),
                func.pg_input_is_valid(spelling, "double precision"),
            ),
        )

    def archive_plugin_quantity(self, body: ColumnElement):
        document = cast(body, JSON)
        value, samples = (
            func.json_extract_path(document, key, type_=JSON) for key in ("value", "samples")
        )
        unit = func.json_extract_path_text(document, "unit", type_=Text)
        valid_value = self.archive_plugin_number(value)
        valid_unit = unit.in_(("count", "bpm", "ms", "%", "kg", "cm", "m", "s", "kcal"))
        array = func.json_typeof(samples) == "array"
        atom = func.json_array_elements(
            case((array, samples), else_=cast(literal("[]"), JSON)), type_=JSON
        ).column_valued(joins_implicitly=True)
        invalid = select(literal(1)).where(~self.archive_plugin_number(atom)).exists()
        valid_samples = and_(array, ~invalid)
        fields = (
            case((valid_value, literal('"value":') + cast(value, Text) + ","), else_=""),
            case((valid_unit, literal('"unit":') + cast(func.to_json(unit), Text) + ","), else_=""),
            case((valid_samples, literal('"samples":') + cast(samples, Text) + ","), else_=""),
        )
        permitted = literal("{") + func.rtrim(fields[0] + fields[1] + fields[2], ",") + "}"
        return case(
            (or_(valid_value, valid_samples), cast(permitted, JSON)), else_=self.archive_json_null()
        )

    def archive_legacy_hashes(self, candidates: Select):
        return (
            select(literal_column("id", Text), literal_column("digest", Text))
            .select_from(text(f"({POSTGRES_LEGACY_DIGESTS}) AS legacy_hashes"))
            .add_cte(candidates.cte("p11_legacy_candidates"), nest_here=True)
            .subquery()
        )

    def archive_apple_name_conflict(
        self,
        body: InstrumentedAttribute,
        kind: InstrumentedAttribute[str],
        native_type: InstrumentedAttribute[str],
    ):
        candidate = (
            select(body.label("raw_json"), kind, native_type, literal("export").label("channel"))
            .correlate(body.class_)
            .cte("archive_apple_candidate", nesting=True)
        )
        conflict = text(f"(WITH {POSTGRES_APPLE_REFERENCES} SELECT unsafe FROM public_conflict) p")
        return (
            select(literal_column("unsafe"))
            .select_from(conflict)
            .add_cte(candidate)
            .scalar_subquery()
        )

    def archive_apple_admission(self, candidate: Select):
        c = candidate.subquery().c
        return select(
            c.body.label("raw_json"),
            c.channel,
            c.kind,
            c.type,
            literal(False).label("apple_filtered"),
        )

    def archive_garmin_admission(self, candidate: Select):
        return candidate.add_columns(literal(False).label("garmin_filtered"))

    def archive_fit_device_name(
        self, column: ColumnElement | InstrumentedAttribute
    ) -> ColumnElement:
        """The FIT record's device name when it is a JSON string, else NULL."""
        node = func.jsonb_extract_path(column, *FIT_DEVICE_NAME, type_=JSONB)
        return case(
            (
                func.jsonb_typeof(node) == "string",
                func.jsonb_extract_path_text(column, *FIT_DEVICE_NAME, type_=Text),
            )
        )

    def archive_fit_body_text(self, column: ColumnElement | InstrumentedAttribute) -> ColumnElement:
        """An imported FIT file's base64 body, for length arithmetic inside the database."""
        return func.jsonb_extract_path_text(column, FIT_FILE.json_key, "body", type_=Text)

    def archive_fit_body_digest(self, column: ColumnElement) -> ColumnElement:
        """SHA-256 (hex) of a FIT file's decoded body, inside the database; NULL unless the
        stored body is a JSON string of strict base64 (no whitespace, padding only at the end)
        whose exact decoded size is at most MAX_FIT_BYTES. Every check precedes the decode."""
        node = func.jsonb_extract_path(column, FIT_FILE.json_key, "body", type_=JSONB)
        body = func.jsonb_extract_path_text(column, FIT_FILE.json_key, "body", type_=Text)
        length = func.length(body)
        padding = length - func.length(func.rtrim(body, "="))
        strict = and_(
            func.jsonb_typeof(node) == "string",
            length % 4 == 0,
            body.regexp_match("^[A-Za-z0-9+/]*={0,2}$"),
            # Decoded size, exactly and without dividing: 3 * length / 4 - padding.
            length * 3 - padding * 4 <= MAX_FIT_BYTES * 4,
        )
        decoded = func.decode(body, "base64", type_=LargeBinary)
        return case((strict, func.encode(func.sha256(decoded), "hex", type_=Text)))

    def archive_fit_device_admission(self, candidate: Select, label: str | None):
        """Replace the device name by its keyed label before any byte is projected.

        Without a label the admission holds only a body that names no device."""
        body = candidate.subquery().c.raw_json
        named = func.coalesce(self.archive_fit_device_name(body).is_not(None), false())
        if label is None:
            return select(body.label("raw_json")).where(~named)
        path = bindparam(None, list(FIT_DEVICE_NAME), type_=ARRAY(Text))
        keyed = func.jsonb_set(body, path, func.to_jsonb(cast(literal(label), Text)), type_=JSONB)
        return select(
            case((named, keyed), else_=body).label("raw_json"), named.label("fit_filtered")
        )

    def archive_garmin_activity_key(self, identifier: ColumnElement[str]):
        digest = func.encode(func.sha256(self.archive_text_bytes(identifier)), "base64")
        compact = func.rtrim(func.translate(digest, "+/", "-_"), "=")
        return case((func.length(identifier) > 64, "sha256:" + compact), else_=identifier)

    async def archive_canonical_bytes(
        self, session: AsyncSession, admitted: Select, offset: int, length: int
    ):
        fragments = POSTGRES_FRAGMENTS
        if "plugin_quantity" in admitted.selected_columns:
            fragments = POSTGRES_PLUGIN_FRAGMENTS
        elif "apple_filtered" in admitted.selected_columns:
            fragments = POSTGRES_APPLE_FRAGMENTS
        elif "garmin_filtered" in admitted.selected_columns:
            fragments = POSTGRES_GARMIN_FRAGMENTS
        return await project_archive_json(
            session, admitted, fragments, self.archive_order, offset, length
        )

    def archive_scalar(self, column: ColumnElement, path: tuple[str, ...]):
        value = cast(func.jsonb_extract_path(column, *path), Text)
        return case((func.octet_length(value) <= 128, value))

    async def archive_fit_metadata(self, session: AsyncSession, admitted: Select, member: str):
        return (
            await session.execute(archive_fit_scalars(admitted, self.archive_scalar, member))
        ).one_or_none()

    async def plugin_transaction_limits(
        self, session: AsyncSession | AsyncConnection, deadline: float, *, initial: bool = False
    ) -> None:
        # An independent port can still choose transaction isolation after after_begin.
        current = {} if initial else await self.plugin_timeout_settings(session)
        await self._apply_plugin_limits(session, deadline, current)

    async def _apply_plugin_limits(
        self, session: AsyncSession | AsyncConnection, deadline: float, current: dict[str, int]
    ) -> None:
        remaining = max(1, int((deadline - asyncio.get_running_loop().time()) * 1000))
        for name, limit in _PLUGIN_LIMITS:
            value = min(current.get(name) or limit, limit, remaining)
            if current.get(name) != value:
                await self._set_plugin_timeout(session, name, value)

    async def plugin_timeout_settings(
        self, session: AsyncSession | AsyncConnection
    ) -> dict[str, int]:
        settings = await session.execute(
            text(
                "SELECT name, setting::integer FROM pg_settings "
                "WHERE name IN ('statement_timeout', 'lock_timeout')"
            )
        )
        return dict(settings.all())

    async def _set_plugin_timeout(
        self, session: AsyncSession | AsyncConnection, name: str, value: int
    ) -> None:
        await self.control(session, text(f"SET LOCAL {name} = {value}"))

    @asynccontextmanager
    async def plugin_borrowed_limits(self, session: AsyncSession, deadline: float):
        original = await self.plugin_timeout_settings(session)
        await self._apply_plugin_limits(session, deadline, original)
        yield
        for name, value in original.items():
            await self._set_plugin_timeout(session, name, value)

    @contextmanager
    def plugin_port_limits(self, engine: AsyncEngine, deadline: float):
        """Apply a CALL's bound to existing ports that own their own sessions."""
        token = _port_deadline.set((self, engine, deadline, asyncio.current_task()))
        try:
            yield
        finally:
            _port_deadline.reset(token)

    @asynccontextmanager
    async def plugin_connection_scope(self, session: AsyncSession):
        yield

    def plugin_sql_options(self) -> dict[str, Any]:
        return {"stream_results": True, "max_row_buffer": 16, "plugin_pg_stream": True}

    async def plugin_write_marker(self, session: AsyncSession) -> int:
        connection = await session.connection()
        return await connection.run_sync(self.plugin_connection_write_marker)

    def plugin_connection_write_marker(self, connection: Connection) -> int:
        # The backend can retain counters from an earlier commit until stats flush.
        # Compare two samples from the same checkout instead of testing the XID.
        # Without statistics the counters stay at zero, so an assigned XID counts
        # as a possible write rather than reporting that nothing was written.
        return int(
            connection.scalar(
                text(
                    "SELECT CASE WHEN current_setting('track_counts') = 'on' THEN "
                    "COALESCE((SELECT sum(n_tup_ins + n_tup_upd + n_tup_del) "
                    "FROM pg_stat_xact_all_tables), 0) "
                    "WHEN pg_current_xact_id_if_assigned() IS NULL THEN 0 ELSE 1 END"
                )
            )
        )

    async def plugin_borrowed_transaction(self, session: AsyncSession) -> None:
        pass

    @asynccontextmanager
    async def plugin_sql_scope(self, session: AsyncSession, deadline: float | None):
        if deadline is not None:
            await self.plugin_transaction_limits(session, deadline)
        yield

    def plugin_sql_error(self, error: BaseException) -> str:
        return {
            "25006": "transaction_readonly",
            "57014": "transaction_timeout",
            "55P03": "transaction_busy",
        }.get(getattr(getattr(error, "orig", error), "sqlstate", ""), "sql_execution_failed")

    async def clock(self, session: AsyncSession) -> datetime:
        return await session.scalar(text("SELECT clock_timestamp()"))

    async def read_revision(self, session: AsyncSession) -> tuple[object, ...] | None:
        """The MVCC visibility of *all* committed writers, including other processes.

        A snapshot includes in-flight XIDs: their later commit must invalidate a hit
        even when no new XID was allocated. Own writes are invisible to that marker,
        so a transaction with an assigned XID must bypass the cache. Keep unusually
        large active-transaction lists out of the bounded process cache as well.
        XIDs are cluster-wide: unrelated databases can cause conservative misses too.
        """
        snapshot, writing = (
            await session.execute(
                text("SELECT pg_current_snapshot()::text, pg_current_xact_id_if_assigned()::text")
            )
        ).one()
        if writing is not None or len(snapshot) > 4096:
            return None
        return (session.get_bind(), snapshot)

    async def credential_lock(self, session: AsyncSession, namespace: int) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
            {"namespace": namespace, "key": CREDENTIAL_LOCK_KEY},
        )

    def concurrency(self, requested: int) -> int:
        return requested

    def pool_options(self, concurrency: int, garmin: bool, *, url) -> dict[str, Any]:
        # Notification/type owners and waiters, watchdog, OAuth, archive and API reads.
        return {"pool_size": 3 * concurrency + 3 + (2 if garmin else 0), "max_overflow": 0}


class _StreamingCursor(AsyncAdapt_asyncpg_ss_cursor):
    __slots__ = ("single_row", "archive_connection")

    def _buffer_rows(self):
        if not self.single_row:
            return super()._buffer_rows()
        # The default asyncpg adapter prefetches 50 rows even with yield_per=1.
        portal: Any = self._cursor
        self._rowbuffer.extend(await_only(portal.fetch(1)))

    def close(self):
        # The pinned adapter drops its reference without closing the server portal.
        portal: Any = self._cursor
        try:
            if self.archive_connection is not None and portal is not None and portal._portal_name:
                self._close_archive_portal(portal, self.archive_connection)
        finally:
            super().close()

    def _close_archive_portal(self, portal: Any, connection: Connection) -> None:
        try:
            await_only(finish_plugin_cleanup(portal._close_portal(_ARCHIVE_PORTAL_CLOSE_TIMEOUT)))
        except BaseException as error:
            task = asyncio.current_task()
            failed = not isinstance(error, asyncio.CancelledError) or error.__cause__ is not None
            if isinstance(error, TimeoutError) or (
                failed and task is not None and task.cancelling()
            ):
                # Abort the underlying transport before SQLAlchemy discards the checkout.
                self._connection.terminate()
                connection.invalidate(error)
            raise error from None


class _StreamingExecutionContext(PGExecutionContext_asyncpg):
    def create_server_side_cursor(self) -> DBAPICursor:
        single_row = self.execution_options.get("single_row_stream", False)
        archive = (
            self.root_connection if self.root_connection is _archive_connection.get() else None
        )
        if not single_row and archive is None:
            return super().create_server_side_cursor()
        # SQLAlchemy keeps the cursor it creates here for execution and error cleanup.
        adapted: Any = self._dbapi_connection.dbapi_connection
        stream = _StreamingCursor(adapted)
        stream.single_row = single_row
        stream.archive_connection = archive
        return type_cast(DBAPICursor, stream)


@event.listens_for(Engine, "engine_connect")
def _install_streaming_context(connection: Connection) -> None:
    if connection.dialect.execution_ctx_cls is PGExecutionContext_asyncpg:
        connection.dialect.execution_ctx_cls = _StreamingExecutionContext


@event.listens_for(PGDialect_asyncpg, "do_execute")
def _plugin_pg_execute(
    cursor: Any, statement: str, parameters: tuple[Any, ...], context: Any
) -> bool:
    if not context.execution_options.get("plugin_pg_stream"):
        return False
    # SQLAlchemy's pinned asyncpg adapter only binds a portal here. A statement with
    # no columns must be explicitly executed before SQLAlchemy closes its cursor.
    adapted = cursor._adapt_connection
    try:
        prepared, columns = await_only(
            adapted._prepare(statement, cursor._invalidate_schema_cache_asof)
        )
        if columns:
            return False
        cursor._rowcount = await_only(_execute_columnless(adapted, prepared, parameters))
    except (PostgresError, InterfaceError, OSError, TimeoutError) as error:
        cursor._handle_exception(error)
        raise
    context._is_server_side = False
    return True


async def _execute_columnless(adapted: Any, prepared: Any, parameters: tuple[Any, ...]) -> int:
    # asyncpg describes both DML without RETURNING and SELECT with zero columns as
    # empty metadata. Bounded portal execution handles both using the command tag.
    if adapted._transaction is None:
        await adapted._start_transaction()
    portal = await prepared.cursor(*parameters)
    total = 0
    try:
        protocol = portal._connection._protocol
        while True:
            rows, status, done = await protocol.execute(
                portal._state, portal._portal_name, 50, True, None
            )
            total += len(rows)
            if total > SQL_ROWS or done:
                break
    finally:
        original = sys.exception()
        try:
            await finish_plugin_cleanup(portal._close_portal(None))
        except (PostgresError, InterfaceError, OSError, TimeoutError) as cleanup_error:
            if original is None:
                raise
            raise original from cleanup_error
    if total > SQL_ROWS:
        raise SqlError("sql_result_budget")
    if total:
        return total
    count = re.fullmatch(rb"(?:SELECT|UPDATE|DELETE|MERGE|INSERT \d+) (\d+)", status or b"")
    return int(count[1]) if count else -1


async def finish_plugin_cleanup[T](cleanup: Coroutine[Any, Any, T]) -> T:
    """Wait for database cleanup despite repeated cancellation of its owner."""
    pending = asyncio.create_task(cleanup)
    cancelled: asyncio.CancelledError | None = None
    while not pending.done():
        try:
            await asyncio.wait((pending,))
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
    if cancelled is not None:
        raise cancelled from (None if pending.cancelled() else pending.exception())
    return pending.result()


def plugin_portal_cleanup(cursor: object) -> Callable[[], None] | None:
    if not isinstance(cursor, AsyncAdapt_asyncpg_ss_cursor):
        return None
    portal: Any = cursor._cursor
    if portal is None:
        return None

    def close() -> None:
        await_only(portal._close_portal(None))

    return close


_port_deadline: ContextVar[tuple[PostgreSQL, AsyncEngine, float, asyncio.Task | None] | None] = (
    ContextVar("plugin_port_deadline", default=None)
)

type CheckoutTimer = tuple[AsyncEngine | None, asyncio.Task | None, asyncio.Timeout]
_checkout_timers: ContextVar[tuple[CheckoutTimer, ...]] = ContextVar(
    "plugin_checkout_timers", default=()
)


@asynccontextmanager
async def first_plugin_checkout(engine: AsyncEngine | None, deadline: float):
    """Stop the acquisition timer on the first connection in the owning task."""
    if asyncio.get_running_loop().time() >= deadline:
        raise CheckoutUnavailable()
    timer = asyncio.timeout_at(deadline)
    scope = (engine, asyncio.current_task(), timer)
    token = _checkout_timers.set((*_checkout_timers.get(), scope))
    try:
        async with timer:
            yield
    except PoolTimeout:
        if timer.when() is not None:
            raise CheckoutUnavailable() from None
        raise
    except TimeoutError:
        if timer.expired():
            raise CheckoutUnavailable() from None
        raise
    finally:
        _checkout_timers.reset(token)


@event.listens_for(Engine, "engine_connect")
def _plugin_checkout_complete(connection: Connection) -> None:
    for engine, owner, timer in _checkout_timers.get():
        if (engine is None or connection.engine is engine.sync_engine) and (
            asyncio.current_task() is owner and timer.when() is not None and not timer.expired()
        ):
            timer.reschedule(None)


@dataclass
class PluginPortCommits:
    engine: AsyncEngine | None
    owner: asyncio.Task | None = field(default_factory=asyncio.current_task)
    sessions: set[Session] = field(default_factory=set)
    connections: dict[Connection, tuple[Session, int | None]] = field(default_factory=dict)
    pending: set[Session] = field(default_factory=set)
    observed: bool = False
    confirmed: bool = False

    @contextmanager
    def observe(self):
        token = _port_commits.set(self)
        try:
            yield
        finally:
            _port_commits.reset(token)


_port_commits: ContextVar[PluginPortCommits | None] = ContextVar(
    "plugin_port_commits", default=None
)


def _active_port_commits() -> PluginPortCommits | None:
    scope = _port_commits.get()
    return scope if scope is not None and asyncio.current_task() is scope.owner else None


@event.listens_for(Session, "after_transaction_create")
def _observe_port_session(session: Session, transaction: SessionTransaction) -> None:
    scope = _active_port_commits()
    if scope is not None and transaction.parent is None:
        scope.sessions.add(session)


@event.listens_for(Session, "after_begin")
def _observe_port_connection(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    scope = _port_commits.get()
    if scope is None or session not in scope.sessions or transaction.parent is not None:
        return
    if scope.engine is None or connection.engine is scope.engine.sync_engine:
        scope.connections[connection] = (session, None)
        scope.observed = True


@event.listens_for(Engine, "before_cursor_execute")
def _observe_port_statement(
    connection: Connection,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    scope = _port_commits.get()
    if scope is None or connection not in scope.connections:
        return
    session, before = scope.connections[connection]
    if before is not None:
        return
    if not re.match(r"\s*(SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b", statement, re.IGNORECASE):
        return
    # Leave SET TRANSACTION first. Do not observe the probe itself.
    del scope.connections[connection]
    marker = database(connection).plugin_connection_write_marker(connection)
    scope.connections[connection] = (session, marker)


@event.listens_for(Engine, "commit")
def _observe_port_commit(connection: Connection) -> None:
    # async_sessionmaker.begin() can finish in a shielded child task. The exact
    # connection was registered by the port owner when its session began.
    scope = _port_commits.get()
    if scope is None or connection not in scope.connections:
        return
    session, before = scope.connections[connection]
    if (
        before is not None
        and database(connection).plugin_connection_write_marker(connection) > before
    ):
        scope.pending.add(session)


@event.listens_for(Session, "after_commit")
def _confirm_port_commit(session: Session) -> None:
    scope = _port_commits.get()
    if scope is not None and session in scope.pending and not session.in_nested_transaction():
        scope.confirmed = True
        scope.pending.remove(session)


@event.listens_for(Session, "after_begin")
def _limit_plugin_port(
    _session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    scope = _port_deadline.get()
    if scope is None or transaction.parent is not None:
        return
    dialect, engine, deadline, owner = scope
    if connection.engine is engine.sync_engine and asyncio.current_task() is owner:
        target = AsyncConnection(engine, connection)
        await_only(dialect.plugin_transaction_limits(target, deadline, initial=True))


# Only PostgreSQL is installed by the application. Test adapters live under tests/support.
DATABASES: dict[str, PostgreSQL] = {"postgresql": PostgreSQL()}


def for_dialect(name: str) -> PostgreSQL:
    try:
        return DATABASES[name]
    except KeyError:
        raise RuntimeError(f"Unsupported database dialect: {name}") from None


def text_bytes(session: AsyncSession, value: SQLColumnExpression[Any]):
    text_value = cast(value, Text)
    if session.get_bind().dialect.name == "sqlite":
        return func.length(cast(text_value, LargeBinary))
    return func.octet_length(text_value)


def for_bind(bind) -> PostgreSQL:
    return for_dialect(bind.dialect.name)


def database(target: Any) -> PostgreSQL:
    """Resolve SQL primitives and decorated operations through the same binding rules.

    Sessions and Alembic operations expose get_bind(); session factories keep their
    engine in kw. Engines and connections already carry their dialect. An unbound
    factory uses the production implementation, which can handle a dry run without
    opening a connection. A bound target always goes through the dialect registry.
    """
    if hasattr(target, "get_bind"):
        bind = target.get_bind()
    elif hasattr(target, "kw"):
        bind = target.kw.get("bind")
    else:
        bind = target
    if bind is None:
        return DATABASES["postgresql"]
    return for_bind(bind)


def dialect_insert(session: AsyncSession, table):
    return database(session).insert(table)


def database_operation[**P, R](operation: Callable[P, R]) -> Callable[P, R]:
    """Dispatch a database-specific operation through the same adapter as SQL primitives.

    The first argument is a session, a session factory, an engine or migration operations.
    The default adapter always executes the PostgreSQL implementation. Tests install
    alternate implementations; these do not enter the production import graph.
    """

    first_parameter = next(iter(signature(operation).parameters))

    @wraps(operation)
    def dispatch(*args: P.args, **kwargs: P.kwargs) -> R:
        target: Any = args[0] if args else kwargs[first_parameter]
        return database(target).implementation(operation)(*args, **kwargs)

    return dispatch
