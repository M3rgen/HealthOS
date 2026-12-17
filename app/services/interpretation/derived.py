"""Bounded read-model rebuilds; dirty results are never returned as current."""

import logging
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    Integer,
    Select,
    Text,
    cast,
    literal,
    null,
    or_,
    select,
    text,
    type_coerce,
    union_all,
    update,
)
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.contracts import SessionFactory
from app.db.dialect import database, database_operation, dialect_insert
from app.db.postgres import BUILD_LOCK
from app.models.derived import DerivedDay
from app.models.identity_queries import plan_each_query
from app.services.readers import (
    PreparedDayInputs,
    refresh_coverage_hours,
    refresh_heart_hours,
    refresh_step_hours,
)

from .canonical_daily import METHOD, SELECTED_METHOD, bounds, canonical_day
from .canonical_types import SelectedBuildContext, SelectedBuildRequest, bind_prepared_day

logger = logging.getLogger(__name__)
MAX_RANGE_DAYS = 366
REFRESH_BATCH = 16
BUILD_FAILED = "derived_build_failed"


@dataclass(frozen=True)
class _PreparedRevision:
    key: tuple[date, str, str]
    revision: int
    inputs: PreparedDayInputs


class RetryReport(TypedDict):
    """Day counts only. processed = succeeded + failed + stale.

    skipped counts days needing no retry: no failed row, or one another builder
    repaired before the fence. A stale day was rebuilt while its source changed;
    the refresh queue builds it again, so it is not a failure.
    """

    candidates: int
    processed: int
    succeeded: int
    failed: int
    stale: int
    skipped: int


def _method(context: SelectedBuildContext | None) -> str:
    return METHOD if context is None else f"{SELECTED_METHOD}:{context.selection_key}"


def _key(day: date, timezone: str, method: str):
    return (DerivedDay.day == day, DerivedDay.timezone == timezone, DerivedDay.method == method)


def _check(first: date, last: date) -> int:
    days = (last - first).days + 1
    if not 1 <= days <= MAX_RANGE_DAYS:
        raise ValueError("Türetilmiş veri aralığı 1–366 gün olmalı.")
    return days


def _failure(exc: BaseException) -> dict:
    # Stored in place of a result: the build of THIS revision failed. Only the exception
    # type is kept, never its message (it may quote source values).
    return {"build_error": {"reason_codes": [BUILD_FAILED], "error_type": type(exc).__name__}}


def build_failed(result: object) -> bool:
    return isinstance(result, dict) and "build_error" in result


def _error(day: date, revision: int | None = None) -> dict:
    item = {"date": day.isoformat(), "state": "error", "result": None}
    if revision is not None:
        item["revision"] = revision
    return item | {"reason_codes": [BUILD_FAILED]}


async def register_range(
    session: AsyncSession,
    first: date,
    last: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
) -> None:
    """Persist requested work before a bounded worker runs; no archive-wide discovery."""
    days = _check(first, last)
    rows = []
    for offset in range(days):
        day = first + timedelta(days=offset)
        start, stop = bounds(day, timezone)
        rows.append(
            dict(
                day=day,
                timezone=timezone,
                method=_method(context),
                window_start=start,
                window_stop=stop,
                civil_start=datetime.combine(day, time.min, UTC),
                civil_stop=datetime.combine(day + timedelta(days=1), time.min, UTC),
            )
        )
    await session.execute(
        dialect_insert(session, DerivedDay.__table__).values(rows).on_conflict_do_nothing()
    )


async def rebuild_day(
    session: AsyncSession,
    day: date,
    timezone: str,
    *,
    retry_failed: bool = False,
    context: SelectedBuildContext | None = None,
    prepared: _PreparedRevision | None = None,
) -> dict:
    method = _method(context)
    # Lock BEFORE creating a missing day or reading any inputs. Writers acquire the shared
    # lock inside their triggers. They invalidate after this transaction commits, including
    # when the day did not exist when the writer started. No source row lock is taken here.
    if not await build_fence(session):
        row = (
            await session.execute(
                select(DerivedDay.revision, DerivedDay.built_revision, DerivedDay.result).where(
                    *_key(day, timezone, method)
                )
            )
        ).first()
        if row is not None and row[0] == row[1] and build_failed(row[2]):
            return _error(day, row[0])
        return {"date": day.isoformat(), "state": "stale", "result": None}
    if not retry_failed:
        await register_range(session, day, day, timezone, context=context)
    await plan_each_query(session)
    row = (
        await session.execute(
            select(DerivedDay)
            .where(*_key(day, timezone, method))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    # Recheck AFTER the fence: another builder may have repaired this candidate while
    # we waited. Maintenance never creates cold days or overwrites a healthy result.
    if retry_failed and (row is None or not build_failed(row.result)):
        return {"date": day.isoformat(), "state": "skipped", "result": None}
    if row is None:
        raise RuntimeError("Derived day registration is missing")
    revision = row.revision
    if (
        context is not None
        and not retry_failed
        and row.built_revision == revision
        and row.result is not None
        and (
            not context.account_inputs
            or "_scoped_input_members" in row.result
            or build_failed(row.result)
        )
    ):
        return _current(day, revision, row.result)
    try:
        if context is None:
            result = await canonical_day(session, day, timezone)
        else:
            inputs = (
                prepared.inputs
                if prepared is not None
                and prepared.key == (day, timezone, method)
                and prepared.revision == revision
                else None
            )
            request = SelectedBuildRequest(day, timezone, context.selection_key, prepared=inputs)
            with bind_prepared_day(session, request):
                selected = await context.build(session, day, timezone)
                result = selected.model_dump(mode="json", exclude_unset=True)
                if selected.input_members is not None:
                    result["_scoped_input_members"] = selected.input_members
    except SQLAlchemyError:
        raise  # the transaction itself failed; nothing is recorded for this revision
    except Exception as exc:
        # Isolated: this revision is recorded as failed instead of blocking its range
        # and the refresh queue. Any later source change makes it pending again.
        logger.warning("Derived day build failed: %s", type(exc).__name__)
        result = _failure(exc)
    await session.execute(
        update(DerivedDay)
        .where(*_key(day, timezone, method))
        .values(
            result=result,
            built_revision=revision,
            computed_at=datetime.now(UTC),
            build_count=DerivedDay.build_count + 1,
        )
        .execution_options(synchronize_session=False)
    )
    # A mutation in this transaction during calculation must remain pending as well.
    current = (
        await session.execute(select(DerivedDay.revision).where(*_key(day, timezone, method)))
    ).scalar_one()
    if current != revision:
        return {"date": day.isoformat(), "state": "stale", "result": None}
    return _current(day, revision, result)


def _current(day: date, revision: int, result: dict) -> dict:
    if build_failed(result):
        return _error(day, revision)
    item = {"date": day.isoformat(), "state": "current", "revision": revision, "result": result}
    private = {"_input_members", "_scoped_input_members"}
    if not private.isdisjoint(result):
        item["result"] = {key: value for key, value in result.items() if key not in private}
    return item


async def _record_pending_failure(
    session: AsyncSession,
    day: date,
    timezone: str,
    revision: int,
    exc: Exception,
    *,
    method: str = METHOD,
) -> None:
    """Record a rolled-back build's failure only if its work is still pending.

    The key and source revision must still match, and either the built revision must
    lag or the result must be absent, just as in the refresh queue. A completed result
    (including an already recorded error) owns its timestamp and build count.
    """
    # Rollback released the build lock. Another builder may have completed this SAME
    # revision before this transaction; revision alone cannot identify pending work.
    # Keep eligibility in the UPDATE so checking and recording are one atomic write.
    await session.execute(
        update(DerivedDay)
        .where(
            *_key(day, timezone, method),
            DerivedDay.revision == revision,
            or_(
                DerivedDay.built_revision != DerivedDay.revision,
                DerivedDay.result.is_(None),
            ),
        )
        .values(
            result=_failure(exc),
            built_revision=revision,
            computed_at=datetime.now(UTC),
            build_count=DerivedDay.build_count + 1,
        )
        .execution_options(synchronize_session=False)
    )


async def build_day(
    sessions: SessionFactory,
    day: date,
    timezone: str,
    revision: int | None = None,
    *,
    context: SelectedBuildContext | None = None,
    prepared: _PreparedRevision | None = None,
) -> dict:
    """One day in its own short transaction: the build lock covers this day only.

    A failure stays with its day. ``revision`` is the committed revision the caller saw;
    a non-transient database error is then recorded only while that revision is pending.
    A source write in between leaves the new revision pending; a successful builder's
    committed result is preserved. Transient errors stay unrecorded and pending.
    """
    try:
        async with sessions() as session, session.begin():
            if prepared is not None:
                return await rebuild_day(session, day, timezone, context=context, prepared=prepared)
            return await rebuild_day(session, day, timezone, **_context_arg(context))
    except Exception as exc:
        logger.warning("Derived day build failed: %s", type(exc).__name__)
        if revision is not None and not isinstance(exc, (OperationalError, InterfaceError)):
            try:
                async with sessions() as session, session.begin():
                    await _record_pending_failure(
                        session, day, timezone, revision, exc, method=_method(context)
                    )
            except Exception as again:
                logger.warning("Derived day failure not recorded: %s", type(again).__name__)
        return _error(day)


class _ContextArg(TypedDict, total=False):
    context: SelectedBuildContext


def _context_arg(context: SelectedBuildContext | None) -> _ContextArg:
    return {} if context is None else {"context": context}


async def build_range(
    sessions: SessionFactory,
    first: date,
    last: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
    account_inputs: bool = False,
) -> int:
    """Build cold or pending days BEFORE a range is read, one transaction per day.

    Ingestion then waits for one day's build at most, never for a whole range, and the
    reader's own transaction (possibly REPEATABLE READ) builds nothing. A revision that
    already failed is not retried here; a later source change makes it pending again.
    Days are registered (committed) first, so every failure has a revision to record.
    Safe without the lock: a writer either bumps the committed row or commits before
    the day's build acquires the lock and reads its inputs.
    """
    if account_inputs and context is not None:
        context = replace(context, account_inputs=True)
    async with sessions() as session, session.begin():
        await register_range(
            session, first, last, timezone, context=context
        )  # also bounds the range
        missing = DerivedDay.result.is_(None)
        if account_inputs:
            missing = or_(
                missing,
                (
                    DerivedDay.result["_scoped_input_members"].as_string().is_(None)
                    & DerivedDay.result["build_error"].as_string().is_(None)
                ),
            )
        rows = (
            await session.execute(
                select(
                    DerivedDay.day,
                    DerivedDay.revision,
                    DerivedDay.built_revision,
                    missing,
                ).where(
                    DerivedDay.day >= first,
                    DerivedDay.day <= last,
                    DerivedDay.timezone == timezone,
                    DerivedDay.method == _method(context),
                )
            )
        ).all()
    pending = [
        (day, revision)
        for day, revision, built, empty in sorted(rows)
        if revision != built or empty
    ]
    if context is not None and context.prepare is not None and len(pending) > 1:
        if await _preparation_barrier(sessions):
            await _build_prepared(sessions, pending, timezone, context)
            return len(pending)
    for day, revision in pending:
        await build_day(sessions, day, timezone, revision, **_context_arg(context))
    return len(pending)


async def _preparation_barrier(sessions: SessionFactory) -> bool:
    # Drain writers whose triggers may have run before the range registration committed.
    # The lock is released before opening the first snapshot.
    try:
        async with sessions() as session, session.begin():
            return await build_fence(session)
    except SQLAlchemyError:
        return False


def _pending_chunks(pending: list[tuple[date, int]]) -> Iterator[list[tuple[date, int]]]:
    chunk = []
    for item in pending:
        if chunk and (item[0] - chunk[0][0]).days >= REFRESH_BATCH:
            yield chunk
            chunk = []
        chunk.append(item)
    if chunk:
        yield chunk


async def _prepare_chunk(
    sessions: SessionFactory, days: tuple[date, ...], timezone: str, context: SelectedBuildContext
) -> dict[date, _PreparedRevision]:
    if context.prepare is None:
        return {}
    method = _method(context)
    try:
        async with sessions() as session, database(session).readonly(session, repeatable=True):
            await plan_each_query(session)
            rows = await session.execute(
                select(DerivedDay.day, DerivedDay.revision).where(
                    DerivedDay.day.in_(days),
                    DerivedDay.timezone == timezone,
                    DerivedDay.method == method,
                )
            )
            revisions = {day: revision for day, revision in rows}
            requested = tuple(day for day in days if day in revisions)
            inputs = await context.prepare(session, requested, timezone) if requested else None
    except SQLAlchemyError:
        return {}
    return {
        day: _PreparedRevision((day, timezone, method), revisions[day], item)
        for day, item in (inputs or {}).items()
    }


async def _build_prepared(
    sessions: SessionFactory,
    pending: list[tuple[date, int]],
    timezone: str,
    context: SelectedBuildContext,
) -> None:
    for chunk in _pending_chunks(pending):
        prepared = await _prepare_chunk(sessions, tuple(day for day, _ in chunk), timezone, context)
        for day, revision in chunk:
            if day in prepared:
                await build_day(
                    sessions, day, timezone, revision, context=context, prepared=prepared.pop(day)
                )
            else:
                await build_day(sessions, day, timezone, revision, context=context)


def check_retry_range(first: date, last: date, timezone: str) -> int:
    """Validate the whole maintenance request before opening any database session."""
    days = _check(first, last)
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Geçerli bir IANA saat dilimi gerekli.") from exc
    return days


async def retry_failed_range(
    sessions: SessionFactory,
    first: date,
    last: date,
    timezone: str,
    *,
    dry_run: bool = False,
    context: SelectedBuildContext | None = None,
) -> RetryReport:
    """Retry only existing build_error rows of the requested method in an explicit bounded window.

    Each day commits independently. Database failures roll back to the existing error
    marker; no unlocked fallback write can overwrite a concurrent successful build.
    Cancellation propagates, rolling back only the active day. Pending failed results
    are eligible too: the fenced build reads their latest source revision.
    """
    days = check_retry_range(first, last, timezone)
    async with sessions() as session:
        rows = (
            await session.execute(
                select(DerivedDay.day, DerivedDay.result)
                .where(
                    DerivedDay.day >= first,
                    DerivedDay.day <= last,
                    DerivedDay.timezone == timezone,
                    DerivedDay.method == _method(context),
                )
                .order_by(DerivedDay.day)
            )
        ).all()
    candidates = [day for day, result in rows if build_failed(result)]
    report = RetryReport(
        candidates=len(candidates),
        processed=0,
        succeeded=0,
        failed=0,
        stale=0,
        skipped=days - len(candidates),
    )
    if dry_run:
        return report
    for day in candidates:
        try:
            async with sessions() as session, session.begin():
                item = await rebuild_day(
                    session, day, timezone, retry_failed=True, **_context_arg(context)
                )
        except Exception as exc:
            logger.warning("Derived day retry failed: %s", type(exc).__name__)
            item = _error(day)
        state = item["state"]
        if state == "skipped":
            report["skipped"] += 1
            continue
        report["processed"] += 1
        report[
            "succeeded" if state == "current" else "stale" if state == "stale" else "failed"
        ] += 1
    return report


async def derived_range(
    session: AsyncSession,
    first: date,
    last: date,
    timezone: str,
    *,
    context: SelectedBuildContext | None = None,
) -> dict:
    days = _check(first, last)
    rows = (
        (
            await session.execute(
                select(DerivedDay)
                .where(
                    DerivedDay.day >= first,
                    DerivedDay.day <= last,
                    DerivedDay.timezone == timezone,
                    DerivedDay.method == _method(context),
                )
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    cached = {row.day: row for row in rows}
    results = []
    for offset in range(days):
        day = first + timedelta(days=offset)
        row = cached.get(day)
        if row is not None and row.result is not None and row.revision == row.built_revision:
            results.append(_current(day, row.revision, row.result))
        elif context is None:
            results.append(await rebuild_day(session, day, timezone))
        else:
            results.append({"date": day.isoformat(), "state": "stale", "result": None})
    # Recheck ALL revisions after builds: a change during a build may invalidate another
    # cached day of this response. Source writes outside this transaction are fenced.
    revisions = (
        await session.execute(
            select(DerivedDay.day, DerivedDay.revision, DerivedDay.built_revision).where(
                DerivedDay.day >= first,
                DerivedDay.day <= last,
                DerivedDay.timezone == timezone,
                DerivedDay.method == _method(context),
            )
        )
    ).all()
    versions = {day: (revision, built) for day, revision, built in revisions}
    for item in results:
        if versions.get(date.fromisoformat(item["date"])) != (item.get("revision"),) * 2:
            item.update(state="stale", result=None)
            item.pop("reason_codes", None)
    return {
        "schema_version": "1",
        "method_version": METHOD if context is None else SELECTED_METHOD,
        "timezone": timezone,
        "source_selection": "none" if context is None else "core",
        **({} if context is None else {"selection_key": context.selection_key}),
        "days": results,
    }


# The per-day result arm of a counted item statement comes after every input arm.
ITEM_DAY_ARM = 1000


class ItemArms(Protocol):
    """Arms placed before the per-day results in one item statement (the count arm).

    ``columns`` name and type the arm columns after the integer ``tag``; ``order`` names
    the columns each arm's rows are ordered by after the tag (``lead`` those before it).
    ``consume`` takes each arm row in order; ``ready`` runs before each day is yielded,
    after the arm rows that precede it."""

    @property
    def columns(self) -> tuple[tuple[str, Any], ...]: ...

    @property
    def order(self) -> tuple[str, ...]: ...

    @property
    def lead(self) -> tuple[str, ...]:
        """Columns ordered before the tag: a batched statement's batch."""
        ...

    def arms(self, session: AsyncSession) -> Sequence[Select]: ...

    def result_values(self, day: Any) -> Mapping[str, Any]:
        """Values of the per-day result rows for arm columns (e.g. their batch)."""
        ...

    def consume(self, row: Any) -> None: ...

    async def ready(self, day: date) -> None:
        """Every arm row the day depends on was consumed; called before each day."""
        ...


@dataclass(frozen=True)
class DailyCacheRead:
    dates: tuple[date, ...]
    timezone: str
    selection_key: str
    revisions: dict[date, tuple[int, int, bool]]
    # With ``accounting``: each row's stored scoped members, skipped scopes and whether
    # its build failed, read in the same revision projection (no result document).
    accounting: Mapping[date, tuple[object, object, bool]] = field(default_factory=dict)

    @property
    def method(self) -> str:
        return f"{SELECTED_METHOD}:{self.selection_key}"

    def stale(self) -> bool:
        return any(self._current_revision(day) is None for day in self.dates)

    def revision_of(self, day: date) -> int | None:
        """The day's revision when it is current, else ``None``."""
        return self._current_revision(day)

    def _current_revision(self, day: date) -> int | None:
        version = self.revisions.get(day)
        if version is not None and version[0] == version[1] and not version[2]:
            return version[0]
        return None

    def card(self) -> dict:
        return {
            "schema_version": "1",
            "method_version": SELECTED_METHOD,
            "timezone": self.timezone,
            "source_selection": "core",
            "selection_key": self.selection_key,
            "days": [],
        }

    def _statement(self, session: AsyncSession, counts: ItemArms | None) -> Select:
        keys = _range_keys(self.dates[0], self.dates[-1], self.timezone, self.method)
        days = (
            DerivedDay.day,
            DerivedDay.timezone,
            DerivedDay.method,
            DerivedDay.revision,
            DerivedDay.built_revision,
            DerivedDay.result,
        )
        if counts is None:
            return select(*days).where(*keys).order_by(DerivedDay.day)
        # One ordered statement: the input arms (by native ID), then the per-day results.
        # The arms first: they settle the columns the results arm leaves blank.
        tail = tuple((column.key, column.type) for column in days)
        arms = [arm.add_columns(*_blank(tail)) for arm in counts.arms(session)]
        given = counts.result_values(DerivedDay.day)
        results = select(
            literal(ITEM_DAY_ARM, Integer).label("tag"),
            *(
                type_coerce(given[name], kind).label(name)
                if name in given
                else cast(null(), kind).label(name)
                for name, kind in counts.columns
            ),
            *days,
        ).where(*keys)
        union = union_all(*arms, results).subquery("cache_items")
        lead = (union.c[name] for name in counts.lead)
        ordered = (union.c[name] for name in counts.order)
        return select(union).order_by(*lead, union.c.tag, *ordered, union.c.day)

    async def items(
        self,
        session: AsyncSession,
        *,
        account_inputs: bool = False,
        counts: ItemArms | None = None,
    ) -> AsyncGenerator[dict, None]:
        statement = self._statement(session, counts)
        rows = await database(session).stream_one(session, statement)
        try:
            row = await rows.fetchone()
            for day in self.dates:
                if counts is not None:
                    # The arm rows before this day (a batched statement's next batch).
                    while row is not None and row.tag != ITEM_DAY_ARM:
                        counts.consume(row)
                        # Release each input row before requesting the next.
                        row = None
                        row = await rows.fetchone()
                    await counts.ready(day)
                revision = self._current_revision(day)
                if row is None or row.day > day:
                    yield _stale_cache_item(day, revision)
                    continue
                if (
                    revision is not None
                    and (row.day, row.timezone, row.method) == (day, self.timezone, self.method)
                    and row.revision == row.built_revision == revision
                    and row.result is not None
                ):
                    item = _current(day, revision, row.result)
                    if account_inputs and item["state"] == "current":
                        if "_scoped_input_members" in row.result:
                            item["input_members"] = row.result["_scoped_input_members"]
                        else:
                            item = _stale_cache_item(day, revision)
                else:
                    item = _stale_cache_item(day, revision, failed=build_failed(row.result))
                yield item
                del item
                # Release the decoded result before requesting the next row.
                row = None
                row = await rows.fetchone()
        finally:
            await rows.close()


def _blank(columns: Sequence[tuple[str, Any]]) -> list:
    """Typed NULL placeholders for another arm's columns."""
    return [cast(null(), kind).label(name) for name, kind in columns]


def _stale_cache_item(day: date, revision: int | None, *, failed: bool = False) -> dict:
    item = {"date": day.isoformat(), "state": "stale"}
    if revision is None:
        return item | {"result": None}
    # A revision recheck changes the state in place on the original current/error shape.
    if failed:
        return item | {"result": None, "revision": revision}
    return item | {"revision": revision, "result": None}


def _range_keys(first: date, last: date, timezone: str, method: str):
    return (
        DerivedDay.day >= first,
        DerivedDay.day <= last,
        DerivedDay.timezone == timezone,
        DerivedDay.method == method,
    )


async def daily_cache_read(
    session: AsyncSession,
    first: date,
    last: date,
    timezone: str,
    *,
    context: SelectedBuildContext,
    accounting: bool = False,
) -> DailyCacheRead:
    """The revision vector of a range; with ``accounting`` the same statement also
    projects each row's private scoped accounting, skipped scopes and build failure."""
    dates = tuple(first + timedelta(days=offset) for offset in range(_check(first, last)))
    empty = or_(DerivedDay.result.is_(None), cast(DerivedDay.result, Text) == "null")
    columns = [DerivedDay.day, DerivedDay.revision, DerivedDay.built_revision, empty]
    if accounting:
        columns += [
            DerivedDay.result["_scoped_input_members"],
            DerivedDay.result[("scope", "skipped")],
            DerivedDay.result["build_error"],
        ]
    rows = await session.execute(
        select(*columns).where(*_range_keys(first, last, timezone, _method(context)))
    )
    revisions, found = {}, {}
    for day, revision, built, is_empty, *private in rows:
        revisions[day] = (revision, built, is_empty)
        if private:
            members, skipped, failure = private
            found[day] = (members, skipped, failure is not None)
    return DailyCacheRead(dates, timezone, context.selection_key, revisions, found)


class DerivedRefresh:
    def __init__(self, sessions: SessionFactory, *, context: SelectedBuildContext | None = None):
        self.sessions = sessions
        self.context = context

    async def run(self) -> int:
        """At most sixteen registered days per run, one transaction each, restart-safe.

        Cold days are seeded by explicit range requests, never by scanning the archive.
        After an interruption/rollback the row stays pending; revision differences ARE the
        queue. A day whose build fails is recorded as failed for its revision and skipped,
        so it cannot hold the queue; a later source change makes it pending again.
        """
        await refresh_heart_hours(self.sessions)
        # Step hour packets: repair, then a bounded slice of the initial fill (never a request).
        await refresh_step_hours(self.sessions)
        # Coverage hour cells: repair, then a bounded slice of the initial fill.
        await refresh_coverage_hours(self.sessions)
        async with self.sessions() as session:
            keys = (
                await session.execute(
                    select(DerivedDay.day, DerivedDay.timezone, DerivedDay.revision)
                    .where(
                        DerivedDay.method == _method(self.context),
                        or_(
                            DerivedDay.revision != DerivedDay.built_revision,
                            DerivedDay.result.is_(None),
                        ),
                    )
                    .order_by(DerivedDay.day, DerivedDay.timezone)
                    .limit(REFRESH_BATCH)
                )
            ).all()
        count = 0
        for day, timezone, revision in keys:
            await build_day(self.sessions, day, timezone, revision, **_context_arg(self.context))
            count += 1
        return count


@database_operation
async def build_fence(session: AsyncSession) -> bool:
    """Only a fresh statement snapshot can follow the invalidation fence.

    One round trip per build: CASE evaluates the lock only under READ COMMITTED, so a
    REPEATABLE READ or SERIALIZABLE transaction gets False and takes no lock.
    """
    fenced = await session.scalar(
        text(
            "SELECT CASE WHEN pg_catalog.current_setting('transaction_isolation') = "
            f"'read committed' THEN pg_catalog.pg_advisory_xact_lock({BUILD_LOCK}) IS NOT NULL "
            "ELSE false END"
        )
    )
    return fenced is True
