"""Append-only results of plugin analysis, independent of the installed release."""

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    Double,
    Identity,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.guards import GuardSet

TABLE = "plugin_metric_results"
WINDOW_COLUMNS = ("plugin_id", "owner_key", "local_id", "window_key")


class PluginMetricResult(Base):
    __tablename__ = TABLE
    __table_args__ = (
        UniqueConstraint(*WINDOW_COLUMNS, "result_version", name="uq_plugin_metric_version"),
        UniqueConstraint(*WINDOW_COLUMNS, "input_digest", name="uq_plugin_metric_input"),
        Index("ix_plugin_metric_history", "plugin_id", "owner_key", "local_id", "id"),
        CheckConstraint(
            "result_version > 0 AND format_version > 0 AND "
            "(read_contract IS NULL OR read_contract > 0)",
            name="positive_versions",
        ),
        CheckConstraint("window_stop_us > window_start_us", name="window_order"),
        CheckConstraint("entry_bytes BETWEEN 1 AND 131072", name="entry_size"),
        CheckConstraint("provenance IN ('host_read', 'declared')", name="provenance"),
        CheckConstraint(
            "cutoff_basis IN ('read_snapshot', 'invocation_start')", name="cutoff_basis"
        ),
        CheckConstraint(
            "value IS NOT NULL OR (missing_reason IS NOT NULL AND length(missing_reason) > 0)",
            name="missing_reason",
        ),
        CheckConstraint(
            " AND ".join(
                f"length({column}) = 64"
                for column in (
                    "owner_key",
                    "window_key",
                    "release_digest",
                    "input_digest",
                    "result_digest",
                )
            ),
            name="digest_lengths",
        ),
        CheckConstraint(
            " AND ".join(
                f"length({column}) > 0"
                for column in (
                    "plugin_id",
                    "local_id",
                    "owner_kind",
                    "plugin_version",
                    "release_kind",
                    "method_version",
                    "unit",
                    "timezone",
                    "inputs",
                    "evidence",
                    "coverage",
                )
            ),
            name="required_text",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True, autoincrement=True)
    plugin_id: Mapped[str] = mapped_column(String(33))
    local_id: Mapped[str] = mapped_column(String(48))
    owner_key: Mapped[str] = mapped_column(CHAR(64))
    owner_kind: Mapped[str] = mapped_column(String(12))
    result_version: Mapped[int] = mapped_column(BigInteger)
    format_version: Mapped[int] = mapped_column(SmallInteger)
    read_contract: Mapped[int | None] = mapped_column(SmallInteger)
    plugin_version: Mapped[str] = mapped_column(String(127))
    release_kind: Mapped[str] = mapped_column(String(16))
    release_digest: Mapped[str] = mapped_column(CHAR(64))
    method_version: Mapped[str] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(Text)
    parameters: Mapped[str | None] = mapped_column(Text)
    window_start_us: Mapped[int] = mapped_column(BigInteger)
    window_stop_us: Mapped[int] = mapped_column(BigInteger)
    timezone: Mapped[str] = mapped_column(String(255))
    window_key: Mapped[str] = mapped_column(CHAR(64))
    provenance: Mapped[str] = mapped_column(String(12))
    cutoff_basis: Mapped[str] = mapped_column(String(20))
    cutoff_us: Mapped[int] = mapped_column(BigInteger)
    produced_us: Mapped[int] = mapped_column(BigInteger)
    inputs: Mapped[str] = mapped_column(Text)
    evidence: Mapped[str] = mapped_column(Text)
    coverage: Mapped[str] = mapped_column(Text)
    selection: Mapped[str | None] = mapped_column(Text)
    input_digest: Mapped[str] = mapped_column(CHAR(64))
    result_digest: Mapped[str] = mapped_column(CHAR(64))
    value: Mapped[float | None] = mapped_column(Double)
    missing_reason: Mapped[str | None] = mapped_column(Text)
    uncertainty: Mapped[str | None] = mapped_column(Text)
    entry_bytes: Mapped[int] = mapped_column(BigInteger)


GUARDS = GuardSet()
GUARDS.append_only(TABLE)
