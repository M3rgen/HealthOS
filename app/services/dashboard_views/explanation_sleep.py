"""Read the choice ledger once for the winning sleep groups."""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import instant_text
from app.core.timeutil import as_utc
from app.models.sleep_choices import MAIN, SleepMainChoiceEvent
from app.schemas.dashboard_explanation import (
    ExplanationEvent,
    ExplanationInterval,
    ExplanationSleep,
)
from app.services.archive import StoredChoice

from .explanation_history import HistoryWindow, event_time
from .explanation_metadata import CellKey, Metadata
from .sleep_sessions import SleepGroup, group_roles, session_key, sleep_choice_ranges


@dataclass(frozen=True)
class SelectedSleep:
    group: SleepGroup
    provider: str
    source: str
    ranges: tuple[tuple[datetime, datetime], ...]

    @classmethod
    def from_group(cls, group: SleepGroup, scope: HistoryWindow) -> "SelectedSleep | None":
        if group.source is None or group.state != "listed" or not group.items:
            return None
        return cls(
            group,
            group.source["provider"],
            group.source["source"],
            sleep_choice_ranges(group.day, scope.zone, scope.window),
        )

    def accepts(self, choice: StoredChoice) -> bool:
        return (choice.provider, choice.source) == (self.provider, self.source) and any(
            start <= choice.end < stop for start, stop in self.ranges
        )


def sleep_result(
    group: SleepGroup, choice: StoredChoice | None, scope: HistoryWindow
) -> ExplanationSleep:
    roles = group_roles(group, scope.zone, [choice] if choice is not None else ())
    main = roles.main
    return ExplanationSleep(
        state=group.state,
        main_by=roles.main_by,
        main_session_key=main.key if main is not None else None,
        main_interval=_interval(main.start, main.end) if main is not None else None,
        choice_stale=roles.choice_stale,
    )


def _interval(start: datetime, end: datetime) -> ExplanationInterval:
    return ExplanationInterval(start=instant_text(start), end=instant_text(end))


async def sleep_history(
    session: AsyncSession,
    meta: Metadata,
    groups: dict[date, SleepGroup],
    scope: HistoryWindow,
    aliases: dict[CellKey, str | None],
) -> dict[date, ExplanationSleep]:
    selected = [
        item for group in groups.values() if (item := SelectedSleep.from_group(group, scope))
    ]
    outcomes = {
        group.day: sleep_result(group, None, scope)
        for group in groups.values()
        if group.state != "listed"
    }
    if not selected:
        return outcomes
    event = SleepMainChoiceEvent
    clauses = [
        and_(
            event.provider == item.provider,
            event.source == item.source,
            event.end_time >= start,
            event.end_time < stop,
        )
        for item in selected
        for start, stop in item.ranges
    ]
    query = (
        select(
            event.id,
            event.provider,
            event.source,
            event.method,
            event.start_time,
            event.end_time,
            event.action,
            event.created_at,
        )
        .where(or_(*clauses))
        .order_by(event.id)
    )
    rows = await meta.read(session, query, event.__tablename__)
    if rows is None:
        meta.refused.update(
            ("sleep_choices", (item.group.day, "sleep_seconds")) for item in selected
        )
        return outcomes
    latest = _collect_choices(meta, selected, rows, aliases)
    outcomes.update(
        (item.group.day, sleep_result(item.group, latest.get(item.group.day), scope))
        for item in selected
    )
    return outcomes


def _collect_choices(
    meta: Metadata,
    selected: list[SelectedSleep],
    rows: list[tuple],
    aliases: dict[CellKey, str | None],
) -> dict[date, StoredChoice]:
    latest = {}
    for identifier, provider, source, method, left, right, action, at in rows:
        choice = StoredChoice(
            identifier, provider, source, method, as_utc(left), as_utc(right), action
        )
        for context in selected:
            if not context.accepts(choice):
                continue
            cell: CellKey = (context.group.day, "sleep_seconds")
            latest[cell[0]] = choice
            meta.add(
                cell,
                ExplanationEvent(
                    kind="sleep_main" if action == MAIN else "sleep_auto",
                    relation="owner_choice",
                    provider=provider,
                    source=aliases[cell],
                    at=event_time(at),
                    version=None,
                    from_hash=None,
                    to_hash=None,
                    session_key=session_key(provider, source, method, choice.start, choice.end),
                    interval=_interval(choice.start, choice.end),
                ),
                f"{identifier:020}",
            )
    return latest
