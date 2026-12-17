"""Append-only Apple export file packages (migration 20261203_0055_apple_packages).

A package records the digest and size of a fully read upload. The member rows
hold ZIP directory metadata. Neither table holds the upload bytes. Both refuse
UPDATE and DELETE, as well as TRUNCATE on PostgreSQL.
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.guards import GuardSet

PACKAGES = "apple_import_packages"
MEMBERS = "apple_import_package_members"
TABLES = (PACKAGES, MEMBERS)
_ID = BigInteger()


class AppleImportPackage(Base):
    __tablename__ = PACKAGES
    __table_args__ = (
        CheckConstraint("format IN ('zip','xml')", name="format"),
        CheckConstraint(
            "member_list IN ('complete','capped','too_large','unreadable','none')",
            name="member_list",
        ),
        Index("ix_apple_import_packages_sha256", "sha256", "import_id"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True, autoincrement=True)
    import_id: Mapped[int] = mapped_column(_ID, ForeignKey("apple_imports.id"), unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    format: Mapped[str] = mapped_column(String(8), nullable=False)
    member_list: Mapped[str] = mapped_column(String(16), nullable=False)
    member_count: Mapped[int | None] = mapped_column(BigInteger)
    members_listed: Mapped[int] = mapped_column(Integer, nullable=False)
    skipped_members: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    skipped_elements: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AppleImportPackageMember(Base):
    __tablename__ = MEMBERS
    __table_args__ = (
        CheckConstraint("kind IN ('main','route','ecg','other')", name="kind"),
        UniqueConstraint("package_id", "position"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True, autoincrement=True)
    package_id: Mapped[int] = mapped_column(_ID, ForeignKey(f"{PACKAGES}.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(1024), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    compressed_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    uncompressed_size: Mapped[int] = mapped_column(BigInteger, nullable=False)


GUARDS = GuardSet()
for _table in TABLES:
    GUARDS.append_only(_table)

FUNCTION_BODIES = GUARDS.functions
POSTGRESQL_DDL = GUARDS.postgresql_ddl
