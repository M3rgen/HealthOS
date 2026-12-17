"""Bounded, snapshot-local inputs and dispositions for marked archive reads."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from string import ascii_lowercase

from sqlalchemy import (
    BigInteger,
    Boolean,
    ColumnElement,
    Integer,
    LargeBinary,
    Select,
    String,
    bindparam,
    case,
    cast,
    false,
    func,
    literal,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.selectable import CTE, CompoundSelect

from app.db.archive_projection import ArchiveRevisionSQL

FACT_LIMIT = 1024
BYTE_LIMIT = 65_536
BATCH = 16

CELLS = (
    ("id", String),
    ("physical_key", String),
    ("model", String),
    ("local_claim", Integer),
    ("subtype", String),
    ("provider", String),
    ("direct_writer", Integer),
    ("demo_candidate", Integer),
    ("plugin_candidate", Integer),
    ("core_candidate", Integer),
)
DISPOSITIONS = (("provider", String), ("raw_id", String), ("ambiguous", Integer))


class ArchiveOwnershipOverflow(ValueError):
    """The complete relation does not fit the bounded transport."""


class ArchiveOwnershipIntegrity(ValueError):
    """The ownership proof cannot be represented or its export was incomplete."""


@dataclass(frozen=True)
class ArchiveFacts:
    encoded: bytes = b"[]"
    count: int = 0


@dataclass(frozen=True)
class ArchiveDiscovery:
    facts: ArchiveFacts | None
    families: tuple[str, ...]
    plugin: bool
    demo: bool
    probe_count: int


def archive_fact_parameter(encoded: bytes):
    # An ordinary anonymous bind: the compiled form is cached by statement shape and every
    # execution extracts this statement's own value (pinned by
    # test_archive_fact_parameter_values_are_per_statement).
    return bindparam(None, encoded, type_=LargeBinary())


class _Encoder:
    def __init__(self):
        self.data = BytesIO()
        self.data.write(b"[")
        self.count = 0

    def add(self, values: tuple):
        if self.count == FACT_LIMIT:
            raise ArchiveOwnershipOverflow("count")
        part = json.dumps(
            dict(zip(ascii_lowercase, values, strict=False)),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if self.data.tell() + len(part) + bool(self.count) + 1 > BYTE_LIMIT:
            raise ArchiveOwnershipOverflow("bytes")
        if self.count:
            self.data.write(b",")
        self.data.write(part)
        self.count += 1

    def finish(self):
        self.data.write(b"]")
        return ArchiveFacts(self.data.getvalue(), self.count)


def archive_discovery_export(
    db: ArchiveRevisionSQL,
    cells: CTE,
    *,
    claims: Callable[[str, ReadOnlyColumnCollection], ColumnElement[bool]] | None = None,
):
    """Header and bounded export of C. ``claims`` adds a family's unprefixed writer claims."""
    c = cells.c
    source_key = bounded_archive_field(db, c.physical_key)
    subtype = bounded_archive_field(db, c.subtype)
    # A NULL transport key signals capacity only; the header checks the original keys.
    key = case((or_(c.subtype.is_(None), subtype.is_not(None)), source_key))
    family = tuple(
        func.coalesce(
            func.max(
                case(
                    (
                        (c.core_candidate == 1)
                        & or_(
                            func.substr(c.physical_key, 1, len(provider) + 1) == provider + ":",
                            claims(provider, c) if claims is not None else false(),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        )
        for provider in ("apple", "garmin")
    )
    invalid = c.id.is_(None) | c.physical_key.is_(None) | c.model.is_(None)
    count = func.count()
    probe_count = case((count > FACT_LIMIT + 1, FACT_LIMIT + 1), else_=count)
    header = select(
        literal(0),
        *(literal(None, kind) for _, kind in CELLS),
        *family,
        func.coalesce(func.max(c.plugin_candidate), 0),
        func.coalesce(func.max(c.demo_candidate), 0),
        func.coalesce(func.max(cast(invalid, Integer)), 0),
        probe_count,
    )
    export = (
        select(
            literal(1),
            c.id,
            key,
            c.model,
            c.local_claim,
            subtype,
            c.provider,
            c.direct_writer,
            c.demo_candidate,
            c.plugin_candidate,
            c.core_candidate,
            *(literal(None, Integer) for _ in range(5)),
            literal(None, BigInteger),
        )
        .limit(FACT_LIMIT + 1)
        .subquery()
    )
    return union_all(header, select(export))


async def discover_archive_facts(
    session: AsyncSession, selection: CompoundSelect
) -> ArchiveDiscovery:
    encoder: _Encoder | None = _Encoder()
    header = None
    count = 0
    rows = await session.stream(selection, execution_options={"yield_per": BATCH})
    try:
        async for row in rows:
            tag = row[0]
            if tag == 0:
                if header is not None or any(bit not in (0, 1) for bit in row[-6:-1]):
                    raise ArchiveOwnershipIntegrity
                header = tuple(row[-6:])
            elif tag != 1:
                raise ArchiveOwnershipIntegrity
            else:
                count += 1
                if encoder is not None:
                    if row[2] is None:
                        encoder = None
                    else:
                        try:
                            encoder.add(tuple(row[1:-6]))
                        except ArchiveOwnershipOverflow:
                            encoder = None
    finally:
        await rows.close()
    if header is None or header[-2] or header[-1] != count or count > FACT_LIMIT + 1:
        raise ArchiveOwnershipIntegrity
    families = tuple(name for name, bit in zip(("apple", "garmin"), header[:2], strict=True) if bit)
    return ArchiveDiscovery(
        encoder.finish() if encoder is not None else None,
        families,
        bool(header[2]),
        bool(header[3]),
        count,
    )


def archive_ownership_valid(dispositions: CTE):
    """Certify the bounded export independently of the complete revision input."""
    probe = select(dispositions).limit(FACT_LIMIT + 1).subquery()
    c = probe.c
    # Fixed ASCII atoms. The names and framing take 21 bytes.
    width = func.length(c.provider) + func.length(c.raw_id) + 22
    count = func.count()
    size = case((count == 0, 2), else_=func.coalesce(func.sum(width), 0) + 1)
    return (
        select(
            count.label("owner_count"),
            size.label("owner_bytes"),
            ((count <= FACT_LIMIT) & (size <= BYTE_LIMIT)).label("complete"),
        )
        .cte("archive_ownership_limits")
        .prefix_with("MATERIALIZED")
    )


def archive_revision_with_owners(summary: Select, dispositions: CTE, gate: CTE):
    c = dispositions.c
    g = gate.c
    root = summary.cte("archive_revision_summary").prefix_with("MATERIALIZED")
    header = select(
        literal(0),
        root.c.digest,
        func.coalesce(root.c.population, 0),
        literal(None, String),
        literal(None, String),
        literal(None, Integer),
        g.owner_count,
        g.owner_bytes,
        g.complete,
    ).select_from(gate.outerjoin(root, true()))
    facts = select(
        literal(1),
        literal(None, String),
        literal(None, BigInteger),
        c.provider,
        c.raw_id,
        c.ambiguous,
        literal(None, BigInteger),
        literal(None, BigInteger),
        literal(None, Boolean),
    ).select_from(dispositions.join(gate, g.complete))
    return union_all(header, facts)


async def finish_archive_revision(session: AsyncSession, statement: CompoundSelect):
    encoder = _Encoder()
    header = None
    rows = await session.stream(statement, execution_options={"yield_per": BATCH})
    try:
        async for row in rows:
            tag, digest, population, provider, raw_id, ambiguous, count, size, complete = row
            if tag == 0 and header is None:
                header = digest, population, count, size, complete
            elif (
                tag == 1
                and isinstance(provider, str)
                and isinstance(raw_id, str)
                and ambiguous in (0, 1)
            ):
                try:
                    encoder.add((provider, raw_id, ambiguous))
                except ArchiveOwnershipOverflow:
                    raise ArchiveOwnershipIntegrity from None
            else:
                raise ArchiveOwnershipIntegrity
    finally:
        await rows.close()
    if header is None:
        raise ArchiveOwnershipIntegrity
    return _certified_revision(header, encoder.finish())


def _certified_revision(header: tuple, exported: ArchiveFacts):
    digest, population, count, size, complete = header
    if (
        population is None
        or population < 0
        or (population == 0) != (digest is None)
        or count is None
        or not 0 <= count <= FACT_LIMIT + 1
        or size is None
        or size < 2
        or complete not in (0, 1)
        or bool(complete) != (count <= FACT_LIMIT and size <= BYTE_LIMIT)
    ):
        raise ArchiveOwnershipIntegrity
    if complete:
        if (exported.count, len(exported.encoded)) != (count, size):
            raise ArchiveOwnershipIntegrity
    elif exported.count:
        raise ArchiveOwnershipIntegrity
    # PostgreSQL's Merkle population is numeric.
    return (digest, int(population)), exported if complete else None


def bounded_archive_field(db: ArchiveRevisionSQL, value: ColumnElement):
    return case((func.length(db.archive_text_bytes(value)) <= BYTE_LIMIT, cast(value, String)))
