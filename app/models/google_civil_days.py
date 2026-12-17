"""The sparse civil-day index of Google daily summaries and its invalidation SQL (0063).

A Google daily summary belongs to the civil date its payload names. Most summaries start on
that UTC date; the few that do not (a sample hours or days away, or no start at all) get one
row here, written by the raw-row triggers in the same transaction as the raw write. A row
whose summary later agrees with its start again, or loses a valid date, keeps its raw id with
``civil_day`` NULL; no row is deleted. Every reader filters on a non-NULL key.

The date is decided by one extractor: the relation's own PostgreSQL expression
(``app.db.dialect``), frozen by migration 0063 into ``healthos_google_summary_day`` and tied
to the live compile by tests/test_google_civil_days.py. The trigger DDL below mirrors the
frozen DDL of 0063.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import DDL, Connection, ForeignKey, Index, String, Table, event
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TABLE = "google_summary_discordant_days"
INDEX = "ix_google_summary_discordant_type_day"
FUNCTION = "healthos_google_summary_day"
KINDS = "'daily-resting-heart-rate','daily-heart-rate-variability','daily-oxygen-saturation'"
PAYLOAD_KEYS = (
    ("daily-resting-heart-rate", "dailyRestingHeartRate", "daily_resting_heart_rate"),
    (
        "daily-heart-rate-variability",
        "dailyHeartRateVariability",
        "daily_heart_rate_variability",
    ),
    ("daily-oxygen-saturation", "dailyOxygenSaturation", "daily_oxygen_saturation"),
)
# The raw-row triggers keeping the index: google_summary_discordant_insert and _update.
SYNC_TRIGGERS = tuple(
    f"{TABLE.removesuffix('_days')}_{operation}" for operation in ("insert", "update")
)


class GoogleSummaryDiscordantDay(Base):
    __tablename__ = TABLE
    __table_args__ = (Index(INDEX, "data_type", "civil_day", "raw_id"),)

    raw_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_health_data.id"), primary_key=True)
    data_type: Mapped[str] = mapped_column(String(128), nullable=False)
    civil_day: Mapped[str | None] = mapped_column(String(10))


def pg_civil_select() -> str:
    """The relation's civil-day expression over a ``payload`` argument, as frozen text."""
    from sqlalchemy import literal_column
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.dialects.postgresql import JSONB

    from app.db.dialect import for_dialect
    from app.models.state import RawHealthData

    expression = for_dialect("postgresql").google_summary_day(
        literal_column("payload", JSONB), RawHealthData.__table__
    )
    return str(
        expression.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


@dataclass(frozen=True)
class Extractor:
    """What the catalogue must say about the installed extractor (pg_proc), and the DDL that
    installs it: one declaration for the product, migration 0063 and guard verification."""

    schema: str = "public"
    name: str = FUNCTION
    arguments: str = "payload jsonb"
    result: str = "text"
    language: str = "sql"
    volatility: str = "s"  # STABLE
    parallel: str = "s"  # PARALLEL SAFE
    security_definer: bool = False
    strict: bool = False  # CALLED ON NULL INPUT
    settings: tuple[str, ...] | None = None

    @property
    def signature(self) -> str:
        return f"{self.schema}.{self.name}(jsonb)"

    def body(self, select: str) -> str:
        return f"SELECT {select}"

    def catalog(self, select: str) -> tuple[Any, ...]:
        """The expected row of EXTRACTOR_CATALOG for this declaration."""
        return (
            self.schema,
            self.arguments,
            self.result,
            self.language,
            self.volatility,
            self.parallel,
            self.security_definer,
            self.strict,
            self.settings,
            self.body(select),
        )


EXTRACTOR = Extractor()
# Every function of that name in any schema, as guard verification compares it.
EXTRACTOR_CATALOG = (
    "SELECT n.nspname, pg_get_function_identity_arguments(p.oid), pg_get_function_result(p.oid), "
    "l.lanname, p.provolatile, p.proparallel, p.prosecdef, p.proisstrict, p.proconfig, "
    "p.prosrc "
    "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "JOIN pg_language l ON l.oid = p.prolang WHERE p.proname = :name ORDER BY n.nspname, p.oid"
)
EXTRACTOR_FIELDS = (
    "schema",
    "arguments",
    "result",
    "language",
    "volatility",
    "parallel",
    "security",
    "strict",
    "settings",
    "body",
)


def civil_function_ddl(select: str) -> str:
    if "$civil$" in select:
        raise ValueError("the civil-day expression contains the function's quote tag")
    volatility = {"s": "STABLE"}[EXTRACTOR.volatility]
    parallel = {"s": "SAFE"}[EXTRACTOR.parallel]
    return (
        f"CREATE OR REPLACE FUNCTION {EXTRACTOR.schema}.{EXTRACTOR.name}({EXTRACTOR.arguments}) "
        f"RETURNS {EXTRACTOR.result} LANGUAGE {EXTRACTOR.language} {volatility} "
        f"PARALLEL {parallel} AS $civil${EXTRACTOR.body(select)}$civil$"
    )


def summary_payload(ref: str) -> str:
    arms = " ".join(
        f"WHEN '{kind}' THEN COALESCE({ref}.raw_json -> '{json_key}', "
        f"{ref}.raw_json -> '{payload_key}', {ref}.raw_json -> '{kind}')"
        for kind, json_key, payload_key in PAYLOAD_KEYS
    )
    return f"CASE {ref}.data_type {arms} END"


def civil_key(ref: str) -> str:
    return f"public.{FUNCTION}({summary_payload(ref)})"


def utc_day(moment: str) -> str:
    return f"to_char(({moment}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


def days_in(keys: str) -> str:
    return f"d.day IN (SELECT CAST(k.civil AS date) FROM ({keys}) k WHERE k.civil IS NOT NULL)"


def row_days(alias: str, source: str) -> str:
    return (
        f"SELECT {civil_key(alias)} AS civil {source} UNION ALL "
        f"SELECT {utc_day(alias + '.source_start_time')} {source}"
    )


# The persisted relations the civil arms read; trigger functions never rely on a search path.
RELATIONS = (
    "derived_day_pending",
    "derived_days",
    TABLE,
    "heart_rate_variability",
    "oxygen_saturation",
    "raw_health_data",
    "raw_health_data_seen",
    "raw_health_data_supersessions",
    "raw_source_devices",
    "resting_heart_rate",
)


def qualify(sql: str) -> str:
    relations = "|".join(sorted(RELATIONS))
    return re.sub(rf"\b(FROM|JOIN|INTO|UPDATE) ({relations})\b", r"\1 public.\2", sql)


def append_statement(body: str, statement: str) -> str:
    anchor = "\n    RETURN NULL;\nEND"
    if body.count(anchor) != 1:
        raise ValueError("expected one final RETURN in the trigger function")
    head, _, tail = body.rpartition(anchor)
    return f"{head}\n{statement}{anchor}{tail}"


def pending_insert(arm: str) -> str:
    return (
        "    INSERT INTO public.derived_day_pending (xact, day, timezone, method)\n"
        "      SELECT pg_current_xact_id()::text::bigint, d.day, d.timezone, d.method\n"
        f"      FROM public.derived_days d WHERE {arm}\n"
        "      ON CONFLICT DO NOTHING;"
    )


SYNC_BODY = f"""
DECLARE
    civil text := {civil_key("NEW")};
BEGIN
    IF civil IS NOT NULL AND (NEW.source_start_time IS NULL
        OR {utc_day("NEW.source_start_time")} <> civil) THEN
        INSERT INTO public.{TABLE} (raw_id, data_type, civil_day)
          VALUES (NEW.id, NEW.data_type, civil)
          ON CONFLICT (raw_id) DO UPDATE
            SET civil_day = EXCLUDED.civil_day, data_type = EXCLUDED.data_type;
    ELSE
        UPDATE public.{TABLE} SET civil_day = NULL
          WHERE raw_id = NEW.id AND civil_day IS NOT NULL;
    END IF;
    RETURN NULL;
END
"""
SYNC_CONDITIONS = {
    "google_summary_discordant_insert": ("INSERT", f"NEW.data_type IN ({KINDS})"),
    "google_summary_discordant_update": (
        "UPDATE",
        f"NEW.data_type IN ({KINDS}) AND (CAST(NEW.raw_json AS text) IS DISTINCT FROM "
        "CAST(OLD.raw_json AS text) OR NEW.source_start_time IS DISTINCT FROM "
        "OLD.source_start_time)",
    ),
}


def sync_triggers() -> dict[str, tuple[str, str]]:
    return {
        name: (
            "raw_health_data",
            f"CREATE TRIGGER {name} AFTER {operation} ON raw_health_data FOR EACH ROW "
            f"WHEN ({condition}) EXECUTE FUNCTION healthos_{name}()",
        )
        for name, (operation, condition) in SYNC_CONDITIONS.items()
    }


def _create_function(target: Table, connection: Connection, **kwargs: Any) -> None:
    DDL(civil_function_ddl(pg_civil_select())).execute_if(dialect="postgresql")(
        target, connection, **kwargs
    )


event.listen(GoogleSummaryDiscordantDay.__table__, "after_create", _create_function)
event.listen(
    GoogleSummaryDiscordantDay.__table__,
    "before_drop",
    DDL(f"DROP FUNCTION IF EXISTS public.{FUNCTION}(jsonb)").execute_if(dialect="postgresql"),
)
