"""Count identity rule outcomes from the archive's existing tables."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutil import as_utc
from app.models.identity_constants import REFUTED
from app.models.identity_tables import (
    IdentityDeferredDeletion,
    IdentityReconcileState,
    RawHealthDataSupersession,
    RawSourceChain,
    RawSourceChainEvent,
    RawSourceDecision,
    RawSourcePair,
)
from app.schemas.status import IdentityRuleReport


@dataclass(frozen=True)
class Rule:
    group: str
    rule: str
    scope: Literal["all_time", "last_run", "now"]


OPEN_REASONS: dict[str, str] = {
    "history incomplete: run identity-backfill (a full run) first": "open-history-incomplete",
    "seen alongside another source of its class (two devices, or a rename "
    "the sightings cannot tell apart)": "open-overlaps-earlier",
    "a source of its class ended less than five minutes before": "open-gap-under-5-min",
    "another source of its class appeared in between": "open-source-in-between",
    "more than one source of its class ended before it": "open-several-predecessors",
    "its earlier form belongs to a device with another value of a device "
    "field (form factor or manufacturer): never linked": "open-device-field-conflict",
    "a link between them was rejected or refuted": "open-link-rejected",
    "its predecessor already continues as another source": "open-predecessor-taken",
    "its predecessor has more than one successor candidate": "open-several-successors",
    "another source of its class was seen alongside": "open-seen-alongside",
    "linking would close a cycle": "open-cycle",
}

RULES = (
    Rule("chain", "chain-linked", "all_time"),
    Rule("chain", "chain-linked-on-premise", "all_time"),
    Rule("chain", "chain-refuted", "all_time"),
    *(Rule("chain-open", rule, "last_run") for rule in OPEN_REASONS.values()),
    Rule("chain-open", "open-other", "last_run"),
    Rule("link", "display-name-change", "all_time"),
    Rule("link", "package-suffix-change", "all_time"),
    Rule("link", "source-change", "all_time"),
    Rule("link", "interval-shape-change", "all_time"),
    Rule("link", "growing-interval", "all_time"),
    Rule("link", "duplicate", "all_time"),
    Rule("link", "hollow-name", "all_time"),
    Rule("link", "kept-differing", "last_run"),
    Rule("link", "link-conflict", "last_run"),
    Rule("evidence", "evidence-keys", "all_time"),
    Rule("evidence", "review-distinct", "last_run"),
    Rule("owner", "decision-link", "all_time"),
    Rule("owner", "decision-reject", "all_time"),
    Rule("owner", "decision-confirm", "all_time"),
    Rule("owner", "decision-distinct", "all_time"),
    Rule("owner", "decision-not-distinct", "all_time"),
    Rule("deletion", "deletion-deferred", "all_time"),
    Rule("deletion", "deletion-deferred-open", "now"),
    Rule("deletion", "deletion-kept", "last_run"),
    Rule("deletion", "deletion-suspicious", "last_run"),
)

_RUN_KEYS = {
    "kept_differing": "kept-differing",
    "conflicts": "link-conflict",
    "review_distinct": "review-distinct",
    "deletions_kept": "deletion-kept",
    "deletions_suspicious": "deletion-suspicious",
}


async def _archive_counts(session: AsyncSession) -> Counter[str]:
    counts: Counter[str] = Counter()
    decider = RawSourceChain.decided_by
    premise = RawSourceChain.evidence.contains('"premise"')
    chains = await session.execute(
        select(decider, premise, func.count()).group_by(decider, premise)
    )
    for decided_by, on_premise, count in chains:
        if decided_by in ("backfill", "reconciler"):
            counts["chain-linked"] += count
            if on_premise:
                counts["chain-linked-on-premise"] += count

    event = RawSourceChainEvent.event
    events = await session.execute(select(event, func.count()).group_by(event))
    counts["chain-refuted"] = sum(count for kind, count in events if kind == REFUTED)

    reason = RawHealthDataSupersession.reason
    links = {
        kind: count
        for kind, count in await session.execute(select(reason, func.count()).group_by(reason))
    }
    counts.update(
        {
            rule.rule: links.get(rule.rule, 0)
            for rule in RULES
            if rule.group == "link" and rule.scope == "all_time"
        }
    )

    counts["evidence-keys"] = (
        await session.scalar(select(func.count()).select_from(RawSourcePair)) or 0
    )

    decision = RawSourceDecision.decision
    decisions = {
        kind: count
        for kind, count in await session.execute(select(decision, func.count()).group_by(decision))
    }
    counts.update(
        {
            rule.rule: decisions.get(rule.rule.removeprefix("decision-"), 0)
            for rule in RULES
            if rule.group == "owner"
        }
    )

    total, resolved = (
        await session.execute(
            select(func.count(), func.count(IdentityDeferredDeletion.resolved_at))
        )
    ).one()
    counts["deletion-deferred"] = total
    counts["deletion-deferred-open"] = total - resolved
    return counts


def _nonnegative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _saved_counts(payload: str | None) -> Counter[str] | None:
    if payload is None:
        return None
    try:
        summary = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(summary, dict):
        return None

    counts: Counter[str] = Counter()
    for key, rule in _RUN_KEYS.items():
        count = _nonnegative_int(summary.get(key))
        if count is not None:
            counts[rule] = count

    details = summary.get("open")
    listed = details.get("ambiguous") if isinstance(details, dict) else None
    ambiguous = _nonnegative_int(summary.get("ambiguous"))
    if isinstance(listed, list):
        for entry in listed:
            why = entry.get("why") if isinstance(entry, dict) else None
            rule = OPEN_REASONS.get(why, "open-other") if isinstance(why, str) else "open-other"
            counts[rule] += 1
        counts["open-other"] += max(0, (ambiguous or 0) - len(listed))
    elif ambiguous is not None:
        counts["open-other"] = ambiguous
    return counts or None


async def identity_rule_report(
    session: AsyncSession, *, now: datetime | None = None
) -> IdentityRuleReport:
    """Summarize lifetime, open and latest saved run counts without exposing source details."""
    checked_at = now or datetime.now(UTC)
    counts = await _archive_counts(session)
    state = IdentityReconcileState
    rows = await session.execute(select(state.runs, state.last_finished_at, state.last_result))
    runs = 0
    last_run_at = None
    has_saved_counts = False
    for run_count, finished_at, result in rows:
        runs += run_count
        finished_at = as_utc(finished_at)
        if finished_at is not None and (last_run_at is None or finished_at > last_run_at):
            last_run_at = finished_at
        saved = _saved_counts(result)
        if saved is not None:
            has_saved_counts = True
            counts.update(saved)

    return {
        "checked_at": checked_at.isoformat(),
        "runs": runs,
        "last_run_at": last_run_at.isoformat() if last_run_at is not None else None,
        "rules": [
            {
                "group": rule.group,
                "rule": rule.rule,
                "scope": rule.scope,
                "count": None
                if rule.scope == "last_run" and not has_saved_counts
                else counts[rule.rule],
            }
            for rule in RULES
        ],
    }
