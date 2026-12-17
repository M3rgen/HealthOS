"""Bounded health tools: source reads and a disposable local derived cache."""

import json
import logging
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import Settings, get_settings
from app.core.fit import FIT_FILE
from app.core.json_values import json_values
from app.core.plugin_dispatch_port import ReaderSlot
from app.core.plugin_health_contract import MEASURES
from app.core.provider_scope import (
    ScopePart,
    coverage_presence_part,
    dashboard_part,
    derived_part,
    device_part,
    provider_scope,
    records_part,
    static_part,
)
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.identity_queries import plan_each_query
from app.models.state import RawHealthData
from app.schemas.dashboard import Dashboard, DashboardDay
from app.services.dashboard_views import (
    DailyWinners,
    ReadSnapshot,
    dashboard_data,
    device_report,
    read_scope,
    selected_build_context,
)
from app.services.identities import Chains, Policy
from app.services.interpretation import (
    ACTIONS,
    ARCHIVE_PROTOCOL,
    BudgetError,
    DailyTransfer,
    PublicationMismatch,
    SelectedBuildContext,
    TransferRefused,
    build_range,
    derived_window,
    interpret,
    refusal,
    transfer_window,
)
from app.services.interpretation import ArchiveQuery as ArchiveQuery
from app.services.providers import active_archives
from app.services.readers import DashboardQuery
from app.services.synchronization import coverage_reads, coverage_response

from .archive_cursor import ArchiveRefusal, archive_evidence
from .archive_fit import (
    InconsistentDevices,
    ProjectedChains,
    device_keys,
    device_projection,
    device_signer,
    is_fit_record,
    labelled_record,
)
from .archive_pages import archive_refusal, read_archive_pages
from .codex_chat_thread import HEALTH_TOOL as HEALTH_TOOL
from .journal_tool import journal_page
from .selection_witness import SelectionWitness, UnsendableForm, selection_witness

logger = logging.getLogger(__name__)

DERIVED_BUDGET_BYTES = 64 * 1024
# P07/P08 follow-up: a selection value outside the form table refuses the whole reply (never
# sent unkeyed). Round 3, N2: the reply says the read ran and its result was not delivered, and
# names a fixed form category; the local log adds the field path and the form's traits. Neither
# holds the value, a part of it or its length.
EVIDENCE_FORM_UNSUPPORTED = "evidence_form_unsupported"
EVIDENCE_FORM_TEXT = (
    "Okuma yapıldı ama sonucu gönderilmedi: bu aralıkta, bu sürümün güvenle gönderemeyeceği "
    "biçimde bir arşiv kaydı var (türü form_category alanında). The read ran but its result was "
    "not delivered: an archive record in this range has a form this version cannot send safely "
    "(its kind is in form_category)."
)
# The card's own fields (timezone, detail, reason codes, sizes, suggested range).
ENVELOPE_RESERVE_BYTES = 1024
# Per-record detail; the summary keeps each stream's value, state and uncertainties.
DETAIL_KEYS = ("observations", "source_metadata", "measurement_metadata")
SLEEP_DETAIL_KEYS = ("sessions", "episodes", "timeline")


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


# A day's stream member counts, aligned with its ``result.streams`` (``None``: the stream's
# scope refused its count). Request-local: never part of the card, witness or receipt.
type StreamCounts = Sequence[int | None]


def _summary_group(group: dict, count: int | None) -> dict:
    row = {key: value for key, value in group.items() if key not in DETAIL_KEYS}
    if count is not None:
        row["observation_count"] = count
    if group.get("sleep") is not None:
        row["sleep"] = {
            key: value for key, value in group["sleep"].items() if key not in SLEEP_DETAIL_KEYS
        }
    dates = {item.get("measured_at") for item in group.get("observations", [])}
    if group.get("source") == "manuel" and len(dates) == 1:
        row["measured_at"] = dates.pop()
    return row


def _selected_summary(cell: dict) -> dict:
    evidence = cell.get("evidence")
    return {
        key: value for key, value in cell.items() if key not in {"alternatives", "evidence"}
    } | {
        "evidence": {"digest": evidence["digest"], "count": evidence["count"]}
        if evidence is not None
        else None
    }


def _summary_day(item: dict, counts: StreamCounts | None) -> dict:
    """``counts``: the day's stream member counts from the sealed count arm and the
    dashboard's admitted direct cells, by position (validated first); manual profile rows
    count their own latest entries."""
    result = item.get("result")
    if result is None:
        return item
    if counts is None or len(counts) != len(result["streams"]):
        raise ValueError("daily_stream_counts_unavailable")
    sleep = result["sleep"]
    sleep_summary = {key: value for key, value in sleep.items() if key != "sessions"}
    if sleep.get("state") != "over_limit":
        sleep_summary["session_count"] = len(sleep["sessions"])
    return item | {
        "result": result
        | {
            "streams": [
                _summary_group(group, count)
                for group, count in zip(result["streams"], counts, strict=True)
            ],
            "manual_profile": [
                _summary_group(group, len(group.get("observations", [])))
                for group in result["manual_profile"]
            ],
            "selected": {
                metric: _selected_summary(cell) for metric, cell in result["selected"].items()
            },
            "sleep": sleep_summary,
        }
    }


def _suggested(days: list[dict], selections: dict[str, dict]) -> dict | None:
    """The latest days whose items, in this representation, fit the budget on their own."""
    room, count = DERIVED_BUDGET_BYTES - ENVELOPE_RESERVE_BYTES, 0
    for item in reversed(days):
        room -= _size(item) + _size({"selection": selections[item["date"]]}) + 2
        if room < 0:
            break
        count += 1
    if len(days) <= 1 or count == len(days):
        return None
    count = max(1, count)
    return {"start_date": days[-count]["date"], "end_date": days[-1]["date"]}


def _daily_extra_size(card: dict, selections: dict[str, dict]) -> int:
    # Each field added to a nonempty object costs its single-field encoding, including comma.
    return _size({"derived": card}) + sum(
        _size({"selection": cells}) for cells in selections.values()
    )


def bounded_derived(
    card: dict, selections: dict[str, dict], counts: Mapping[str, StreamCounts | None]
) -> tuple[dict, dict[str, dict]]:
    """One budget for the card and the new per-day winner summaries (``counts`` by date)."""
    full = card | {"detail": "full"}
    full_size = _daily_extra_size(full, selections)
    if full_size <= DERIVED_BUDGET_BYTES:
        return full, selections
    days = [_summary_day(item, counts.get(item["date"])) for item in card["days"]]
    summary = card | {
        "days": days,
        "detail": "summary",
        "reason_codes": ["derived_detail_budget_exceeded"],
        "budget_bytes": DERIVED_BUDGET_BYTES,
        "size_bytes": full_size,
        "suggested_range": _suggested(card["days"], selections),
    }
    summary_size = _daily_extra_size(summary, selections)
    if summary_size <= DERIVED_BUDGET_BYTES:
        return summary, selections
    return card | {
        "days": [],
        "detail": "omitted",
        "reason_codes": ["derived_budget_exceeded"],
        "budget_bytes": DERIVED_BUDGET_BYTES,
        "size_bytes": summary_size,
        "suggested_range": _suggested(days, selections),
    }, selections if len(days) == 1 else {}


@dataclass
class _DeliveryCandidate:
    minimum_envelope: int
    days: list[dict] | None = field(default_factory=list)
    size: int = 0

    def add(self, item: dict, size: int, separator: int) -> None:
        self.size += size + separator
        if self.size + self.minimum_envelope > DERIVED_BUDGET_BYTES:
            self.days = None
        elif self.days is not None:
            self.days.append(item)


def _summary_card(card: dict, size: int, suggested: dict | None) -> dict:
    return card | {
        "detail": "summary",
        "reason_codes": ["derived_detail_budget_exceeded"],
        "budget_bytes": DERIVED_BUDGET_BYTES,
        "size_bytes": size,
        "suggested_range": suggested,
    }


class _DailyDelivery:
    def __init__(self, card: dict, last: date, single: bool):
        self.card = card
        self.last = last
        self.single = single
        self.full_card = card | {"detail": "full"}
        self.full = _DeliveryCandidate(_size({"derived": self.full_card}))
        minimum_summary = _summary_card(card, DERIVED_BUDGET_BYTES + 1, None)
        self.summary = _DeliveryCandidate(_size({"derived": minimum_summary}))
        self.lengths: list[tuple[int, int]] = []
        self.selections: dict[str, dict] = {}

    def add(self, item: dict, selection: dict, counts: StreamCounts | None) -> None:
        extra = _size({"selection": selection})
        summary = _summary_day(item, counts)
        full_size, summary_size = _size(item) + extra, _size(summary) + extra
        separator = 2 if self.lengths else 0
        self.full.add(item, full_size, separator)
        self.summary.add(summary, summary_size, separator)
        self.lengths.append((full_size, summary_size))
        if self.single or self.full.days is not None or self.summary.days is not None:
            self.selections[item["date"]] = selection
        else:
            self.selections.clear()

    def _suggested(self, representation: int) -> dict | None:
        room, count = DERIVED_BUDGET_BYTES - ENVELOPE_RESERVE_BYTES, 0
        for lengths in reversed(self.lengths):
            room -= lengths[representation] + 2
            if room < 0:
                break
            count += 1
        if self.single or count == len(self.lengths):
            return None
        return {
            "start_date": (self.last - timedelta(days=max(1, count) - 1)).isoformat(),
            "end_date": self.last.isoformat(),
        }

    def finish(self) -> tuple[dict, dict[str, dict]]:
        if self.full.days is not None:
            return self.full_card | {"days": self.full.days}, self.selections
        full_size = self.full.size + self.full.minimum_envelope
        summary = _summary_card(self.card, full_size, self._suggested(0))
        summary_size = self.summary.size + _size({"derived": summary})
        if self.summary.days is not None and summary_size <= DERIVED_BUDGET_BYTES:
            return summary | {"days": self.summary.days}, self.selections
        return self.card | {
            "detail": "omitted",
            "reason_codes": ["derived_budget_exceeded"],
            "budget_bytes": DERIVED_BUDGET_BYTES,
            "size_bytes": summary_size,
            "suggested_range": self._suggested(1),
        }, self.selections if self.single else {}


async def read_health(
    sessions: SessionFactory | None, arguments: dict, *, settings: Settings | None = None
) -> dict:
    settings = settings or get_settings()
    with read_scope() as snapshot:
        try:
            result = await _read_health(sessions, arguments, settings=settings)
        except UnsendableForm as error:
            return _unsupported_form(arguments, error)
        return _with_provider_scope(arguments, result, snapshot, settings=settings)


def _unsupported_form(arguments: dict, error: UnsendableForm) -> dict:
    """Log where and what form (local application log only; never the value or its length)."""
    action = arguments.get("action") if isinstance(arguments, dict) else None
    logger.warning(
        "Umay selection evidence refused: field %s, form %s, action %s",
        error.path or "(top)",
        error.form_class,
        action if action in (*ACTIONS, "daily") else "other",
    )
    return refusal(EVIDENCE_FORM_UNSUPPORTED) | {
        "error": EVIDENCE_FORM_TEXT,
        "form_category": error.category,
    }


def _with_provider_scope(
    arguments: dict, result: dict, snapshot: ReadSnapshot, *, settings: Settings | None = None
) -> dict:
    if not isinstance(result, dict) or "error" in result or "provider_scope" in result:
        return result
    query = ArchiveQuery.model_validate(arguments)
    scope = provider_scope(*_scope_parts(query, snapshot, settings=settings))
    return result | {"provider_scope": scope.model_dump(mode="json")}


def _scope_parts(
    query: ArchiveQuery, snapshot: ReadSnapshot, *, settings: Settings | None = None
) -> list[ScopePart]:
    if query.action == "inventory":
        return [static_part("archive_inventory")]
    if query.action == "records":
        return [records_part(query.data_type)]
    if query.action == "devices":
        return [
            device_part(
                plugin_reader=any(r.devices or r.merge_devices for r in snapshot.plugins.readers)
            )
        ]
    if query.action == "daily":
        archives = [(a.name, a.daily is not None) for a in active_archives(settings)]
        return [
            dashboard_part(
                "dashboard_daily",
                archives,
                plugin_reader=_has_plugin_reader(snapshot, "daily", "heart_rate"),
            ),
            derived_part(archives),
        ]
    if query.action == "coverage":
        reads = coverage_reads(query.data_type)
        parts = [coverage_presence_part(google="google" in reads, manual="manual" in reads)]
        if "dashboard" in reads:
            parts.append(
                dashboard_part(
                    "dashboard_day_values",
                    [(a.name, a.daily is not None) for a in active_archives()],
                    plugin_reader=_has_plugin_reader(snapshot, "daily"),
                )
            )
        return parts
    if query.action == "context_journal":
        return [static_part("context_journal")]
    raise ValueError(f"no provider scope for {query.action}")


def _has_plugin_reader(snapshot: ReadSnapshot, *slots: ReaderSlot) -> bool:
    return any(r.callback(slot) is not None for r in snapshot.plugins.readers for slot in slots)


async def _read_health(
    sessions: SessionFactory | None, arguments: dict, *, settings: Settings | None = None
) -> dict:
    try:
        query = ArchiveQuery.model_validate(arguments)
    except (ValueError, KeyError):
        if isinstance(arguments, dict) and arguments.get("archive_protocol") == ARCHIVE_PROTOCOL:
            return archive_refusal("invalid_query")
        if isinstance(arguments, dict) and arguments.get("action") in ACTIONS:
            return refusal("invalid_query")
        raise
    if sessions is None:
        raise RuntimeError("Health archive session factory is not configured")
    if query.archive_protocol:
        return await read_archive_pages(sessions, query, settings or get_settings())
    try:
        witness = _selection_witness(query, settings)
        projection = _device_projection(query, settings)
        source_key = _coverage_key(query, settings)
    except ArchiveRefusal:
        return refusal("archive_record_unavailable")
    if witness is not None and query.action == "daily":
        return await _daily(sessions, query, settings=settings, witness=witness)
    window = derived_window(query) if query.action in ACTIONS else None
    context = selected_build_context(settings) if window is not None else None
    if window is not None:
        # Cold/pending days are built first, one short transaction per day: the build lock
        # never spans a whole range, and no day is built from a REPEATABLE READ snapshot.
        # Every derived read replays its window from the scoped accounting of its days.
        await build_range(sessions, *window, query.timezone, context=context, account_inputs=True)
    async with sessions() as session:
        if query.action in ACTIONS or query.action == "devices":
            # One source/cache/eligibility snapshot across every scientific read; for devices,
            # one snapshot across sightings, links, Apple and Garmin rows (P12a round 8).
            await database(session).control(
                session, text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            )
        await plan_each_query(session)
        if query.action == "devices":
            return await _devices(session, projection)
        if query.action == "inventory":
            return await _inventory(session, query)
        start_date, end_date = query.date_range()
        if witness is not None and query.action in ACTIONS:
            result = await interpret(session, query, context=context, evidence=witness.signer)
            await session.commit()  # disposable derived cache only
            return witness.interpretation(result)
        if query.action == "coverage":
            return await coverage_response(
                session, start_date, end_date, query.timezone, query.data_type, source_key
            )
        if query.action == "context_journal":
            return await journal_page(session, query)
        signer = (
            device_signer(settings or get_settings()) if is_fit_record(query.data_type) else None
        )
        return await _records(session, query, signer)


async def _devices(
    session: AsyncSession,
    projection: Callable[[Mapping[str, Chains]], dict[str, ProjectedChains]] | None,
) -> dict:
    """Umay's device list. The cards are an interface view of the same rows: Umay's answer (and
    what it sends on) stays the row list it was (tests/test_architecture_characterization.py).
    Project first, then assemble (P12a round 7): the dashboard's assembly runs on keyed
    fingerprints and shown fields only, so no choice it makes follows a hidden value. Never
    without the key: no raw or partial list (round 12b). Never a device the owner contradicted
    (round 13): the whole read refuses instead."""
    if projection is None:
        return refusal("archive_record_unavailable")
    try:
        report = dict(await device_report(session, project=projection))
    except InconsistentDevices:
        # Round 13: never a device that joins forms the owner decided are distinct, or that a
        # cycle of live links renames back and forth; nothing of the chains is sent.
        return refusal("device_chains_inconsistent")
    report.pop("groups")
    return report


def _coverage_key(query: ArchiveQuery, settings: Settings | None) -> Callable[[str], str] | None:
    """P12a round 13: Umay's coverage names each Google source by its keyed label (the same as
    a device's keyed fingerprint), never by plain fingerprint characters. Without the evidence
    key the read refuses (``ArchiveRefusal``) before any data is read."""
    if query.action != "coverage":
        return None
    return device_keys(archive_evidence(settings or get_settings())).node


def _device_projection(
    query: ArchiveQuery, settings: Settings | None
) -> Callable[[Mapping[str, Chains]], dict[str, ProjectedChains]] | None:
    """P12a round 12b: Umay's device list is assembled only from keyed inputs. Without the
    evidence key the ``devices`` read refuses (``ArchiveRefusal``) before any data is read, as
    the keyed daily and interpretation reads do; no device name, count or id is sent."""
    if query.action != "devices":
        return None
    return device_projection(archive_evidence(settings or get_settings()))


def _selection_witness(query: ArchiveQuery, settings: Settings | None) -> SelectionWitness | None:
    """P07/P08: daily and interpretation evidence leaves keyed. Without key material the read
    refuses before any SQL; other reads carry no selection evidence and need none."""
    if query.action != "daily" and query.action not in ACTIONS:
        return None
    return selection_witness(settings or get_settings())


async def _daily(
    sessions: SessionFactory,
    query: ArchiveQuery,
    *,
    settings: Settings | None = None,
    witness: SelectionWitness,
) -> dict:
    first, last = query.date_range()
    policy = Policy.from_settings(settings)
    context = selected_build_context(settings, policy=policy)
    dashboard_query = DashboardQuery(last, (last - first).days + 1, query.timezone)
    retry = True
    dates = tuple(first + timedelta(days=n) for n in range((last - first).days + 1))
    while True:
        await build_range(
            sessions, first, last, query.timezone, context=context, account_inputs=True
        )
        winners: DailyWinners = {}
        async with sessions() as session, database(session).readonly(session, repeatable=True):
            await plan_each_query(session)
            # The plan from the revision projection with scoped accounting; the live
            # collection reads the direct archives into the transfer; the one item
            # statement carries the rest, and each day passes the publication gate.
            cache, transfer = await transfer_window(session, dates, query.timezone, context=context)
            if retry and (transfer is None or cache.stale()):
                retry = False
                continue
            dashboard = await dashboard_data(
                session,
                query=dashboard_query,
                settings=settings,
                policy=policy,
                daily_winners=winners,
                direct=transfer.live if transfer is not None else None,
            )
            delivery = _DailyDelivery(cache.card(), last, first == last)
            daily = _DailyRead(dashboard, winners, context, witness, transfer)
            try:
                if transfer is None:
                    # No plan stood on the stored accounting twice: every day changed.
                    raise BudgetError("inputs_changed_retry")
                items = cache.items(session, counts=transfer)
                changed = await _stream_daily(items, daily, delivery)
            except BudgetError:
                # A missing, changed or unexpected paid input, or a window the gate refuses,
                # discards the whole attempt. The second attempt delivers every day stale.
                if retry:
                    retry = False
                    continue
                delivery = _DailyDelivery(cache.card(), last, first == last)
                await _stream_daily(cache.items(session), replace(daily, stale=True), delivery)
                changed = False
        if changed and retry:
            retry = False
            del dashboard, delivery
            continue
        return _daily_reply(dashboard, *delivery.finish())


@dataclass(frozen=True)
class _DailyRead:
    dashboard: Dashboard
    winners: DailyWinners
    context: SelectedBuildContext
    witness: SelectionWitness
    transfer: DailyTransfer | None
    # The attempt was discarded: every day is delivered as changed.
    stale: bool = False


def _daily_reply(dashboard: Dashboard, card: dict, selections: dict[str, dict]) -> dict:
    reply = dict(dashboard)
    reply["days"] = [
        dict(row, selection=selections[row["date"]]) if row["date"] in selections else row
        for row in dashboard["days"]
    ]
    reply["derived"] = card
    return json_values(reply)


def _stale(item: dict, reason: str = "inputs_changed_retry") -> dict:
    """A day that does not leave: a current one loses its revision; nothing of its result
    leaves. ``reason``: changed (retry), or over this read's budget."""
    current = item["state"] == "current"
    stale = {key: value for key, value in item.items() if not (current and key == "revision")}
    return stale | {"state": "stale", "result": None, "reason_codes": [reason]}


async def _stream_daily(
    items: AsyncGenerator[dict, None], read: _DailyRead, delivery: _DailyDelivery
) -> bool:
    dashboard = read.dashboard
    rows = {row["date"]: row for row in dashboard["days"]}
    key = dashboard["selection_key"]
    changed = False
    async with aclosing(items):
        async for found in items:
            item: dict = found
            published, refused = None, False
            stored = item.get("result")
            if isinstance(stored, dict) and "input_bytes" in stored:
                # The stored charged size's form is the reply's, checked before any
                # comparison can withhold the day: a malformed one refuses the reply.
                read.witness.derived_day({"result": {"input_bytes": stored["input_bytes"]}})
            del stored
            if item["state"] == "current" and not read.stale and key == read.context.selection_key:
                try:
                    if read.transfer is None:
                        raise PublicationMismatch("transfer_unplanned")
                    published = read.transfer.publish(item)
                except TransferRefused:
                    refused = True
                except PublicationMismatch:
                    published = None
            if refused:
                # Over this read's budget: said as such, and no retry heals it.
                item = _stale(item, "input_budget_exceeded")
            elif published is None and item["state"] in {"current", "stale"}:
                # A day the gate cannot verify whole is changed: no cached claim leaves.
                item = _stale(item)
            elif published is not None:
                result = published.wire()
                if _agrees_with_live(rows[item["date"]], result, read.winners):
                    item = item | {"result": result}
                else:
                    # The admitted live winner and the verified replay disagree (a civil
                    # window the two populations read differently): changed, not current.
                    item = _stale(item)
                del result
            selection = _daily_selection(rows[item["date"]], item, read.winners, read.context)
            # Project before measuring the budget: tags keep their length, input size may grow.
            witness = read.witness
            counts = published.counts if published is not None else None
            delivery.add(witness.derived_day(item), witness.daily_selection(selection), counts)
            changed |= item.get("reason_codes") == ["inputs_changed_retry"]
            del found, item, published
    return changed


def _daily_selection(
    row: DashboardDay, item: dict, winners: DailyWinners, context: SelectedBuildContext
) -> dict:
    """``days[].selection``: a current day's cells are its verified result's; a plugin
    winner of the live view keeps its own cell (it never inherits core evidence)."""
    result = item.get("result") or {}
    current = item["state"] == "current"
    reason = "derived_build_failed"
    if item["state"] == "stale":
        reason = (item.get("reason_codes") or ["inputs_changed_retry"])[0]
    refused = {
        key
        for key, reason_code in result.get("scope", {}).get("skipped", ())
        if reason_code == "input_budget_exceeded"
    }
    return _selection_cells(
        row,
        result.get("selected", {}) if current else {},
        winners,
        context.selection_key,
        reason,
        refused=refused if current else (),
    )


_DAILY_METRICS = ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")


def _agrees_with_live(row: DashboardDay, result: dict, winners: DailyWinners) -> bool:
    """A verified day leaves current only while the live view's admitted winner of each
    metric (a plugin winner aside) names the same selection, value and, for HRV, the same
    definition as the replayed cell; refusals are the verified result's own."""
    cached = result.get("selected")
    if not isinstance(cached, dict) or cached.keys() != set(_DAILY_METRICS):
        return False
    refused = {
        key
        for key, reason in result.get("scope", {}).get("skipped", ())
        if reason == "input_budget_exceeded"
    }
    day = date.fromisoformat(row["date"])
    for metric, cell in cached.items():
        live = winners[day, metric].admitted(metric, refused)
        if live is not None and live.plugin:
            continue
        selected = asdict(live.selected) if live is not None and live.selected else None
        if (
            selected != cell["selected"]
            or (live.value if live else None) != cell["value"]
            or (metric == "hrv_ms" and (live.definition if live else None) != cell["definition"])
        ):
            return False
    return True


def _selection_cells(
    row: DashboardDay,
    cached: dict,
    winners: DailyWinners,
    key: str,
    reason: str,
    *,
    refused: Collection[str] = (),
) -> dict:
    cells = {}
    day = date.fromisoformat(row["date"])
    for metric in _DAILY_METRICS:
        live = winners[day, metric]
        admitted = live.admitted(metric, refused)
        if metric in cached and (admitted is None or not admitted.plugin):
            cell = _selected_summary(cached[metric])
            cell.pop("rival_records")
            cell.pop("metric")
        else:
            live = admitted if admitted is not None else live
            cell = {
                "selected": asdict(live.selected) if live.selected else None,
                "value": live.value if live.plugin else row[metric],
                "unit": MEASURES["sleep_sessions" if metric == "sleep_seconds" else metric][0],
                "definition": (
                    row["hrv_definition"]
                    if metric == "hrv_ms" and not live.plugin
                    else live.definition
                ),
                "method_version": live.method_version,
                "missing_reason": "plugin_reader_not_cached" if live.plugin else reason,
                "evidence": None,
            }
        cells[metric] = cell | {"selection_key": key}
    return cells


async def _inventory(session: AsyncSession, query: ArchiveQuery) -> dict:
    rows = await session.execute(
        select(
            RawHealthData.data_type,
            func.count(),
            func.min(RawHealthData.source_start_time),
            func.max(RawHealthData.source_start_time),
            func.count(RawHealthData.source_start_time),
        )
        .where(raw_counted())
        .group_by(RawHealthData.data_type)
        .order_by(RawHealthData.data_type)
    )
    return json_values(
        {
            "today": datetime.now(ZoneInfo(query.timezone)).date(),
            "timezone": query.timezone,
            "streams": [
                {
                    "data_type": kind,
                    "count": count,
                    "first": first,
                    "last": last,
                    "undated_count": count - dated,
                }
                for kind, count, first, last, dated in rows
            ],
            "note": "Karantinadaki ve kaynakta silinen kayıtlar hariç. Tarihler kaynak zamanı.",
        }
    )


async def _records(
    session: AsyncSession, query: ArchiveQuery, signer: ArchiveEvidence | None = None
) -> dict:
    start_date, end_date = query.date_range()
    zone = ZoneInfo(query.timezone)
    start = datetime.combine(start_date, time.min, zone).astimezone(UTC)
    stop = datetime.combine(end_date + timedelta(days=1), time.min, zone).astimezone(UTC)
    result = await session.scalars(
        select(RawHealthData)
        .where(
            RawHealthData.data_type == query.data_type,
            # An imported FIT file is never a legacy record, whatever its stored dates say: its
            # body is the binary (bounded reads describe it by a keyed file_id only).
            RawHealthData.data_type != FIT_FILE.name,
            raw_counted(data_types=(query.data_type,)),
            RawHealthData.source_start_time < stop,
            func.coalesce(RawHealthData.source_end_time, RawHealthData.source_start_time) >= start,
        )
        .order_by(RawHealthData.source_start_time, RawHealthData.id)
        .offset(query.offset)
        .limit(query.limit + 1)
    )
    rows = list(result)
    return json_values(
        {
            "data_type": query.data_type,
            "timezone": query.timezone,
            "start_date": query.start_date,
            "end_date": query.end_date,
            "records": [
                {
                    "start": row.source_start_time,
                    "end": row.source_end_time,
                    "source_timezone": row.source_timezone,
                    "payload": labelled_record(row.raw_json, signer)
                    if is_fit_record(row.data_type)
                    else row.raw_json,
                }
                for row in rows[: query.limit]
            ],
            "next_offset": query.offset + query.limit if len(rows) > query.limit else None,
            "note": "Tarihsiz, karantinadaki ve kaynakta silinen kayıtlar hariç.",
        }
    )
