"""Append-only provenance for a successfully compared package import."""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.guards import GuardSet


class PackageImport(Base):
    __tablename__ = "package_imports"
    __table_args__ = (
        CheckConstraint("id > 0", name="id"),
        CheckConstraint(
            "octet_length(manifest_sha256) = 64 "
            "AND manifest_sha256 COLLATE \"C\" ~ '^[0-9a-f]{64}$'",
            name="manifest_sha256",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint("format_version > 0", name="format_version").ddl_if(dialect="postgresql"),
        CheckConstraint(
            "char_length(source_app_version) BETWEEN 1 AND 128", name="source_app_version"
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "source_app_version !~ '[^A-Za-z0-9.!+_-]'", name="source_app_version_chars"
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "json_typeof(source_alembic_heads) = 'array'", name="source_alembic_heads"
        ).ddl_if(dialect="postgresql"),
        CheckConstraint("json_typeof(table_counts) = 'object'", name="table_counts").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint("result = 'passed'", name="result"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_app_version: Mapped[str] = mapped_column(String(128), nullable=False)
    source_alembic_heads: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    table_counts: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    result: Mapped[str] = mapped_column(String(16), nullable=False)


GUARDS = GuardSet()
GUARDS.append_only(PackageImport.__tablename__)
