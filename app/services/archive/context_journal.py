"""Append and read the owner's context statements and medication labels."""

import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutil import as_utc, iana_zone
from app.db.dialect import database
from app.models.context_journal import (
    ENTRIES,
    LABEL_KINDS,
    LABEL_LENGTH,
    MOMENT_KINDS,
    SCORE_KINDS,
    SCORE_MAX,
    SCORE_MIN,
    SPAN_KINDS,
    VALUE,
    WITHDRAWN,
    ContextJournalEntry,
    ContextJournalLabel,
)

MAX_WINDOW = timedelta(days=92)


@dataclass(frozen=True, slots=True, kw_only=True)
class Statement:
    kind: str
    answer: str
    event_at: datetime | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    score: int | None = None
    label_id: UUID | None = None
    precision: str | None = None
    timezone: str


@dataclass(frozen=True, slots=True, kw_only=True)
class JournalEntryView(Statement):
    id: UUID
    utc_offset_minutes: int
    supersedes_id: UUID | None
    entered_at: datetime


@dataclass(frozen=True, slots=True)
class JournalLabelView:
    id: UUID
    kind: str
    name: str
    created_at: datetime


class JournalRefused(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__()
        self.status = status
        self.code = code


def _zone(timezone: str) -> ZoneInfo:
    try:
        return iana_zone(timezone)
    except ValueError:
        pass
    raise JournalRefused(422, "invalid_timezone")


def _reject_extra_fields(statement: Statement) -> None:
    is_value = statement.answer == VALUE
    has_moment = is_value and statement.kind in (*MOMENT_KINDS, *SCORE_KINDS)
    has_window = not is_value or statement.kind in SPAN_KINDS
    if (
        (not has_moment and statement.event_at is not None)
        or (not has_window and (statement.window_start or statement.window_end))
        or (statement.kind not in SCORE_KINDS and statement.score is not None)
        or (not (is_value and statement.kind in LABEL_KINDS) and statement.label_id is not None)
        or (not is_value and statement.precision is not None)
    ):
        raise JournalRefused(422, "field_not_allowed")


def _validate_shape(statement: Statement) -> None:
    _reject_extra_fields(statement)
    is_value = statement.answer == VALUE
    start, end = statement.window_start, statement.window_end
    if is_value and statement.kind not in SPAN_KINDS and statement.event_at is None:
        raise JournalRefused(422, "time_required")
    if (not is_value or statement.kind in SPAN_KINDS) and (
        start is None or (not is_value and end is None) or (end is not None and end <= start)
    ):
        raise JournalRefused(422, "window_required")
    if statement.kind in SCORE_KINDS and statement.score is None:
        raise JournalRefused(422, "score_required")
    if is_value and statement.precision is None:
        raise JournalRefused(422, "precision_required")
    if statement.score is not None and (
        type(statement.score) is not int or not SCORE_MIN <= statement.score <= SCORE_MAX
    ):
        raise JournalRefused(422, "score_range")


def validate_statement(
    statement: Statement, now: datetime, *, closing_interval: bool = False
) -> None:
    _zone(statement.timezone)
    if statement.answer == WITHDRAWN or (
        statement.kind in SCORE_KINDS and statement.answer != VALUE
    ):
        raise JournalRefused(422, "answer_not_allowed")
    _validate_shape(statement)
    start, end = statement.window_start, statement.window_end
    if closing_interval:
        if end is not None and end > now:
            raise JournalRefused(422, "future_time")
        return
    times = (statement.event_at, start, end)
    if any(at is not None and at > now + timedelta(minutes=10) for at in times):
        raise JournalRefused(422, "future_time")
    if any(at is not None and at < now - timedelta(days=366) for at in times):
        raise JournalRefused(422, "too_old")
    if start is not None and end is not None and end - start > MAX_WINDOW:
        raise JournalRefused(422, "window_too_long")


def _closes_interval(statement: Statement, target: ContextJournalEntry | None) -> bool:
    return (
        target is not None
        and target.kind == statement.kind == "feeling_ill"
        and target.answer == statement.answer == VALUE
        and target.window_end is None
        and statement.window_end is not None
        and as_utc(target.window_start) == as_utc(statement.window_start)
    )


def offset_minutes(statement: Statement, now: datetime) -> int:
    anchor = statement.event_at
    if anchor is None and statement.kind in SPAN_KINDS:
        anchor = statement.window_start
    offset = (anchor or statement.window_end or now).astimezone(_zone(statement.timezone))
    delta = offset.utcoffset()
    if delta is None:
        raise JournalRefused(500, "storage_error")
    return int(delta.total_seconds() / 60)


def label_name(raw: str) -> str:
    name = unicodedata.normalize("NFC", raw).strip()
    if not 1 <= len(name) <= LABEL_LENGTH or any(
        unicodedata.category(char).startswith("C") for char in raw
    ):
        raise JournalRefused(422, "invalid_label")
    return name


def _statement(row: ContextJournalEntry) -> Statement:
    return Statement(
        kind=row.kind,
        answer=row.answer,
        event_at=as_utc(row.event_at),
        window_start=as_utc(row.window_start),
        window_end=as_utc(row.window_end),
        score=int(row.score) if row.score is not None else None,
        label_id=row.label_id,
        precision=row.event_precision,
        timezone=row.timezone,
    )


def _entry_view(row: ContextJournalEntry) -> JournalEntryView:
    return JournalEntryView(
        kind=row.kind,
        answer=row.answer,
        event_at=as_utc(row.event_at),
        window_start=as_utc(row.window_start),
        window_end=as_utc(row.window_end),
        score=int(row.score) if row.score is not None else None,
        label_id=row.label_id,
        precision=row.event_precision,
        timezone=row.timezone,
        id=row.id,
        utc_offset_minutes=row.utc_offset_minutes,
        supersedes_id=row.supersedes_id,
        entered_at=as_utc(row.entered_at),
    )


async def _replay(
    session: AsyncSession, entry_id: UUID, statement: Statement, supersedes: UUID | None
) -> JournalEntryView | None:
    existing = await session.get(ContextJournalEntry, entry_id)
    if existing is None:
        return None
    if existing.supersedes_id != supersedes or _statement(existing) != statement:
        raise JournalRefused(409, "id_reused")
    return _entry_view(existing)


async def _existing_successor(session: AsyncSession, target_id: UUID) -> UUID | None:
    return await session.scalar(
        select(ContextJournalEntry.id).where(ContextJournalEntry.supersedes_id == target_id)
    )


async def _target(session: AsyncSession, target_id: UUID) -> ContextJournalEntry:
    target = await session.get(ContextJournalEntry, target_id)
    if target is None:
        raise JournalRefused(404, "not_found")
    return target


async def _check_label(session: AsyncSession, label_id: UUID | None) -> None:
    if label_id is not None:
        label = ContextJournalLabel
        exists = await session.scalar(select(label.id).where(label.id == label_id))
        if exists is None:
            raise JournalRefused(422, "unknown_label")


async def _raced(
    session: AsyncSession, entry_id: UUID, statement: Statement, supersedes: UUID | None
) -> tuple[JournalEntryView, bool]:
    existing = await _replay(session, entry_id, statement, supersedes)
    if existing is not None:
        return existing, False
    if supersedes is not None and await _existing_successor(session, supersedes) is not None:
        raise JournalRefused(409, "already_corrected")
    raise JournalRefused(500, "storage_error")


async def _insert(
    session: AsyncSession,
    entry_id: UUID,
    statement: Statement,
    supersedes: UUID | None,
    now: datetime,
) -> tuple[JournalEntryView, bool]:
    row = ContextJournalEntry(
        id=entry_id,
        kind=statement.kind,
        answer=statement.answer,
        event_at=as_utc(statement.event_at),
        window_start=as_utc(statement.window_start),
        window_end=as_utc(statement.window_end),
        score=statement.score,
        label_id=statement.label_id,
        event_precision=statement.precision,
        timezone=statement.timezone,
        utc_offset_minutes=offset_minutes(statement, now),
        supersedes_id=supersedes,
    )
    adapter = database(session)
    await adapter.begin_savepoint_write(session)
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError as error:
        conflicted = adapter.insert_conflicted(error, ENTRIES, "supersedes_id")
    else:
        return _entry_view(row), True
    if conflicted:
        return await _raced(session, entry_id, statement, supersedes)
    raise JournalRefused(500, "storage_error")


async def record_statement(
    session: AsyncSession, entry_id: UUID, statement: Statement, supersedes: UUID | None = None
) -> tuple[JournalEntryView, bool]:
    existing = await _replay(session, entry_id, statement, supersedes)
    if existing is not None:
        return existing, False
    now = datetime.now(UTC)
    target = await session.get(ContextJournalEntry, supersedes) if supersedes is not None else None
    validate_statement(statement, now, closing_interval=_closes_interval(statement, target))
    await _check_label(session, statement.label_id)
    if supersedes is not None:
        if target is None:
            raise JournalRefused(404, "not_found")
        if target.kind != statement.kind:
            raise JournalRefused(422, "kind_mismatch")
        if await _existing_successor(session, supersedes) is not None:
            return await _raced(session, entry_id, statement, supersedes)
    return await _insert(session, entry_id, statement, supersedes, now)


async def withdraw(
    session: AsyncSession, entry_id: UUID, target_id: UUID, timezone: str
) -> tuple[JournalEntryView, bool]:
    target = await _target(session, target_id)
    statement = Statement(kind=target.kind, answer=WITHDRAWN, timezone=timezone)
    existing = await _replay(session, entry_id, statement, target_id)
    if existing is not None:
        return existing, False
    if await _existing_successor(session, target_id) is not None:
        return await _raced(session, entry_id, statement, target_id)
    if target.answer == WITHDRAWN:
        raise JournalRefused(409, "already_withdrawn")
    return await _insert(session, entry_id, statement, target_id, datetime.now(UTC))


def _chain_query(start: datetime, stop: datetime):
    entry = ContextJournalEntry
    overlaps = or_(
        and_(entry.event_at >= start, entry.event_at < stop),
        and_(
            entry.window_start < stop,
            or_(entry.window_end.is_(None), entry.window_end > start),
        ),
    )
    # Follow both directions in one snapshot. UNION visits each row only once.
    chain = (
        select(entry.id, entry.supersedes_id)
        .where(overlaps, entry.answer != WITHDRAWN)
        .cte("journal_chain", recursive=True)
    )
    chain = chain.union(
        select(entry.id, entry.supersedes_id).join(
            chain, or_(entry.id == chain.c.supersedes_id, entry.supersedes_id == chain.c.id)
        )
    )
    return select(entry, overlaps.label("overlaps")).join(chain, chain.c.id == entry.id)


def _entry_order(row: JournalEntryView) -> tuple[datetime, datetime, UUID]:
    anchor = row.event_at or row.window_start
    if row.kind not in SPAN_KINDS:
        anchor = row.event_at or row.window_end
    return anchor or row.entered_at, row.entered_at, row.id


async def journal_entries(
    session: AsyncSession, start: datetime, stop: datetime, history: bool
) -> tuple[list[JournalEntryView], list[JournalEntryView]]:
    rows = {
        row.id: (_entry_view(row), overlaps)
        for row, overlaps in await session.execute(_chain_query(as_utc(start), as_utc(stop)))
    }
    replaced = {view.supersedes_id for view, _ in rows.values()}
    current, chain = [], []
    for view, overlaps in rows.values():
        if view.id in replaced:
            continue
        if view.answer != WITHDRAWN:
            if not overlaps:
                continue
            current.append(view)
        if history:
            chain.append(view)
            predecessor = view.supersedes_id
            while predecessor is not None and predecessor in rows:
                earlier = rows[predecessor][0]
                chain.append(earlier)
                predecessor = earlier.supersedes_id
    return sorted(current, key=_entry_order), sorted(
        chain, key=lambda row: (row.entered_at, row.id)
    )


def _label_view(row: ContextJournalLabel) -> JournalLabelView:
    return JournalLabelView(row.id, row.kind, row.name, as_utc(row.created_at))


async def journal_labels(session: AsyncSession) -> list[JournalLabelView]:
    label = ContextJournalLabel
    async with database(session).private_sql(session):
        rows = await session.scalars(select(label).order_by(label.created_at, label.id))
        return [_label_view(row) for row in rows]


async def add_label(session: AsyncSession, kind: str, name: str) -> tuple[JournalLabelView, bool]:
    name = label_name(name)
    adapter = database(session)
    async with adapter.private_sql(session):
        return await _add_label(session, kind, name)


async def _label_by_key(session: AsyncSession, key: bytes) -> ContextJournalLabel | None:
    label = ContextJournalLabel
    return await session.scalar(select(label).where(label.name_key == key))


async def _add_label(session: AsyncSession, kind: str, name: str) -> tuple[JournalLabelView, bool]:
    key = name.casefold().encode()
    existing = await _label_by_key(session, key)
    if existing is not None:
        return _label_view(existing), False
    adapter = database(session)
    await adapter.begin_savepoint_write(session)
    label = ContextJournalLabel
    # Skip known keys before the test engine's BEFORE INSERT guard sees them.
    missing = ~select(label.id).where(label.name_key == key).exists()
    insert = (
        adapter.insert(label)
        .from_select(
            ["kind", "name", "name_key"],
            select(literal(kind), literal(name), literal(key)).where(missing),
        )
        .on_conflict_do_nothing(index_elements=[label.name_key])
        .returning(label)
    )
    async with session.begin_nested():
        row = (await session.scalars(insert)).one_or_none()
    if row is not None:
        return _label_view(row), True
    if (existing := await _label_by_key(session, key)) is not None:
        return _label_view(existing), False
    raise JournalRefused(500, "storage_error")
