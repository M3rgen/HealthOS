"""Duration-aware intraday cells and existing, evidence-only sleep sessions."""

from bisect import bisect_left, bisect_right
from collections import OrderedDict, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from typing import Any, cast
from zoneinfo import ZoneInfo

from app.core.daily_validity import publish_ratio
from app.core.normalization import first_number
from app.core.plugin_evidence_codec import Evidence, evidence_for
from app.core.providers import APPLE, GOOGLE
from app.core.records import RecordType
from app.core.timeutil import as_utc, microseconds
from app.models.state import RawHealthData
from app.parsers.common import number, payload_for
from app.parsers.google_daily import DAILY_STEP_FIELDS, daily_steps
from app.parsers.sleep import sleep_measurement_payload
from app.services import readers as boundary
from app.services.identities import google_source, source_alias
from app.services.readers import (
    MAX_SLEEP_SESSIONS,
    SleepInput,
    admitted_step_share,
    raw_reference,
    sleep_window,
)
from app.services.shared import finite_calculation

from .archive_query import ArchiveQuery
from .canonical_daily import bounds, finite
from .canonical_types import CandidateCell, CandidateSleep, CandidateSleepSession, SleepChoiceRead
from .day_selection import DaySelection, DaySelections
from .google_summary_values import reported_platform
from .interpretation_cells import CellPlan, IntradayBudget
from .interpretation_inputs import (
    BudgetError,
    Inputs,
    evidence,
    fallback_source,
    method_details,
    method_key,
)
from .interpretation_series import (
    SealedRead,
    legacy_streams,
    sealed_day,
)
from .interpretation_stats import statistics, statistics_reasons
from .interpretation_types import (
    EmptySelectedSleep,
    Intraday,
    SelectedSleepDay,
    SelectedSleepInterval,
    SelectedSleepIssue,
    SelectedSleepSummary,
    SleepSummary,
)
from .sleep_timeline import interval_stages

MAX_HEART_GAP_SECONDS = 300


@dataclass
class _Candidate:
    raw: RawHealthData
    start: datetime
    end: datetime | None
    value: float | Decimal | None
    field: str
    codes: list[str]


def sleep_summaries(
    derived: dict[str, Any], books: Mapping[date, boundary.AdmissionBook], first: date, last: date
) -> list[SleepSummary]:
    results = []
    for day in derived["days"]:
        if not str(first) <= day["date"] <= str(last) or not day.get("result"):
            continue
        sealed = sealed_day(books, date.fromisoformat(day["date"]))
        for stream in legacy_streams(day["result"], sealed, (SLEEP_METRIC,)):
            if stream["metric"] != "sleep_seconds" or stream.get("sleep") is None:
                continue
            results.append(
                SleepSummary.model_validate(
                    dict(
                        metric="sleep_seconds",
                        source=stream["source"],
                        definition=stream["definition"],
                        method_details=method_details({}, stream["source_metadata"]),
                        unit="s",
                        time_basis="wake_day",
                        date=day["date"],
                        value=stream["value"],
                        sleep=stream["sleep"],
                        reason_codes=sorted(
                            set(stream["uncertainties"] + stream["sleep"]["reason_codes"])
                        ),
                        evidence=[
                            dict(
                                record=r["record"],
                                date=day["date"],
                                value=r["value"],
                                start=r["source_start"],
                                end=r["source_end"],
                                source_timezone=r["source_timezone"],
                                reason_codes=r.get("assumptions") or [],
                            )
                            for r in stream["observations"]
                        ],
                    )
                )
            )
    return results


SLEEP_METRIC = "sleep_seconds"


@dataclass(frozen=True)
class _SleepWitnesses:
    raw: dict[str, dict]
    choices: dict[date, SleepChoiceRead | None]
    apple: dict[tuple[datetime, datetime, str, str], list[tuple[SleepInput, Evidence]]]


def selected_sleep_summaries(
    derived: dict,
    inputs: Inputs,
    first: date,
    last: date,
    *,
    record: DaySelections,
    sealed: SealedRead,
) -> tuple[list[SelectedSleepDay], DaySelections]:
    if not record.covers(first, last, (SLEEP_METRIC,)):
        raise RuntimeError("selection_record_incomplete")
    raw = {
        ref: row.raw_json
        for row in inputs.rows
        if (ref := raw_reference("google", row.id, row.payload_hash)) is not None
    }
    results: list[SelectedSleepDay] = []
    corrections = {}
    apple = defaultdict(list)
    for group in derived.get("apple_sleep", ()):
        evidence = evidence_for(group.evidence.ids)
        apple[group.start, group.end, group.evidence.method_version, evidence.digest].append(
            (group, evidence)
        )
    witnesses = _SleepWitnesses(raw, derived["sleep_choices"], apple)
    zone = ZoneInfo(derived["timezone"])
    for item in derived["days"]:
        day = date.fromisoformat(item["date"])
        state = record.get(day, SLEEP_METRIC)
        if state.state == "selected":
            summary = None
            if not sealed.sleep_withdrawn(day):
                # The gate published the whole group equal to the replay's own.
                summary = _selected_sleep_day(day, item["result"], zone, witnesses)
            if summary is not None:
                results.append(summary)
                continue
            state = DaySelection.uncertain("selected_evidence_unavailable")
            corrections[day, SLEEP_METRIC] = state
        if state.state == "empty":
            results.append(EmptySelectedSleep(date=str(day)))
        else:
            results.append(_sleep_issue(day, state))
    return results, replace(
        record, states=dict(record.states) | corrections
    ) if corrections else record


def _sleep_issue(day: date, state: DaySelection) -> SelectedSleepIssue:
    if state.state not in ("uncertain", "displaced") or state.reason is None:
        raise RuntimeError("selection_record_incomplete")
    return SelectedSleepIssue(date=str(day), state=state.state, reason=state.reason)


def _sleep_main(group: CandidateSleep, choice: SleepChoiceRead | None):
    mains = [row for row in group.sessions if row.role == "main"]
    if len(mains) > 1:
        return False, None
    main = mains[0] if mains else None
    if group.main_session_key != (main.key if main else None):
        return False, None
    if (main is None) != (group.main_by is None):
        return False, None
    if choice is not None and choice.action == "main":
        matching = [row for row in group.sessions if row.key == choice.key]
        if len(matching) == 1:
            return (
                matching[0] is main and group.main_by == "user" and not group.choice_stale
            ), main
        return group.main_by != "user" and group.choice_stale, main
    return group.main_by != "user" and not group.choice_stale, main


def _selected_sleep_day(
    day: date,
    result: dict,
    zone: ZoneInfo,
    witnesses: _SleepWitnesses,
) -> SelectedSleepSummary | None:
    try:
        cell = CandidateCell.model_validate(result["selected"][SLEEP_METRIC])
        group = CandidateSleep.model_validate(result["sleep"])
        return _verified_sleep_day(day, cell, group, zone, witnesses)
    except ValueError:
        return None


def _verified_sleep_day(
    day: date,
    cell: CandidateCell,
    group: CandidateSleep,
    zone: ZoneInfo,
    witnesses: _SleepWitnesses,
) -> SelectedSleepSummary | None:
    """Render a published selected sleep group. The gate compared the cell and the whole
    group with the replay's own; what remains is the producer's own validation (aware
    positive spans, wake day, aliases, choice and roles) and the display rendering."""
    if (
        cell.selected is None
        or group.state == "none"
        or cell.value is None
        or len(group.sessions) > MAX_SLEEP_SESSIONS
        or (group.state == "listed") != bool(group.sessions)
        or (group.sessions and day not in witnesses.choices)
    ):
        return None
    # As the build's ``_sleep``: a choice applies only to a group that lists its sessions.
    choice = witnesses.choices.get(day) if group.sessions else None
    valid, main = _sleep_main(group, choice)
    if not valid:
        return None
    rows = _sleep_intervals(group, cell, day, zone, witnesses)
    if rows is None:
        return None
    return SelectedSleepSummary(
        date=str(day),
        state=group.state,
        source=cell.selected.source,
        provider=cell.selected.provider,
        definition=cell.definition,
        method_version=cell.method_version,
        total_seconds=cell.value,
        total_evidence=cell.evidence,
        asleep_seconds=main.value if main else None,
        main_session_key=group.main_session_key,
        main_session_id=main.session_id if main else None,
        main_by=group.main_by,
        choice_stale=group.choice_stale,
        sessions=rows,
        session_limit=MAX_SLEEP_SESSIONS if group.state == "over_limit" else None,
    )


def _sleep_intervals(
    group: CandidateSleep,
    cell: CandidateCell,
    day: date,
    zone: ZoneInfo,
    witnesses: _SleepWitnesses,
) -> list[SelectedSleepInterval] | None:
    rows = []
    for row in sorted(
        group.sessions,
        key=lambda row: (
            as_utc(datetime.fromisoformat(row.end)),
            as_utc(datetime.fromisoformat(row.start)),
        ),
    ):
        start, end = datetime.fromisoformat(row.start), datetime.fromisoformat(row.end)
        if (
            not _sleep_interval_source(row, cell, witnesses.raw)
            or start.tzinfo is None
            or end.tzinfo is None
            or start >= end
            or end.astimezone(zone).date() != day
        ):
            return None
        if row.selected.provider == APPLE:
            groups = witnesses.apple.get((start, end, row.method_version, row.evidence.digest), [])
            matched = [group for group, evidence in groups if evidence == row.evidence]
            if not matched:
                return None
            timeline = _apple_timeline(matched[0]) if len(matched) == 1 else None
        else:
            timeline = _google_timeline(row, start, end, witnesses.raw)
        rows.append(_sleep_interval(row, timeline))
    return rows


def _sleep_interval_source(
    row: CandidateSleepSession, cell: CandidateCell, raw: dict[str, dict]
) -> bool:
    if cell.selected is None or row.selected.provider != cell.selected.provider:
        return False
    if row.selected.provider != GOOGLE:
        return row.selected.source == cell.selected.source
    if row.evidence.count != 1 or len(row.evidence.ids) != 1:
        return False
    payload = raw.get(row.evidence.ids[0])
    if payload is None:
        return False
    platform = reported_platform(payload)
    # Evidence admission already requires the daily winner's normalized platform.
    return row.selected.source == source_alias(google_source(platform), platform)


def _apple_timeline(group: SleepInput) -> list[dict] | None:
    entries = set()
    ends = {}
    members = set(group.evidence.ids)
    for start, end, label, witness in sorted(group.fragments):
        if witness not in members or not group.start <= start < end <= group.end:
            return None
        if any(other != label and previous > start for other, previous in ends.items()):
            return None
        ends[label] = max(ends.get(label, end), end)
        entries.add((start, end, label))
    return [
        {"start": start.isoformat(), "end": end.isoformat(), "stage": label}
        for start, end, label in sorted(entries)
    ] or None


def _google_timeline(
    row: CandidateSleepSession, start: datetime, end: datetime, raw: dict[str, dict]
) -> list[dict] | None:
    if row.selected.provider == GOOGLE and row.evidence.count == 1:
        payload = raw.get(row.evidence.ids[0])
        if payload and (parsed := sleep_window(payload, start, end + datetime.resolution)):
            span, _ = parsed
            if (span.start_time, span.end_time) == (start, end):
                return interval_stages(sleep_measurement_payload(payload), start, end)
    return None


def _sleep_interval(
    row: CandidateSleepSession, timeline: list[dict] | None
) -> SelectedSleepInterval:
    return SelectedSleepInterval.model_validate(
        {
            "session_key": row.key,
            "session_id": row.session_id,
            "source": row.selected.source,
            "provider": row.selected.provider,
            "start": row.start,
            "end": row.end,
            "role": row.role,
            "method_version": row.method_version,
            "assumptions": row.assumptions,
            "asleep_seconds": row.value,
            "evidence": row.evidence,
            "timeline": timeline,
        }
    )


def _intraday_plans(
    inputs: Inputs,
    query: ArchiveQuery,
    budget: IntradayBudget,
    *,
    builder: boundary.AdmissionBuilder | None = None,
):
    first, last = query.date_range()
    groups = defaultdict(list)
    for raw in inputs.rows:
        kind = raw.data_type
        if kind not in {"steps", "heart-rate"} or (query.data_type and kind != query.data_type):
            continue
        payload = payload_for(RecordType(kind), raw.raw_json)
        metadata = raw.raw_json.get("dataSource")
        source = inputs.source(
            kind,
            metadata,
            fallback_source(raw),
        )
        method = method_key(payload, metadata)
        definition = (
            "linear_sample_interpolation:" if kind == "heart-rate" else "interval_rate:"
        ) + method
        if (query.source and source != query.source) or (
            query.definition and definition != query.definition
        ):
            continue
        key = (kind, source, method)
        groups[key].append(raw)
    plans = []
    windows = [
        bounds(first + timedelta(days=offset), query.timezone)
        for offset in range((last - first).days + 1)
    ]
    starts, stops = zip(*windows, strict=True)
    for (kind, source, method), rows in sorted(groups.items()):
        if kind == "steps":
            rows.sort(
                key=lambda raw: (
                    raw.source_start_time,
                    raw.source_end_time or raw.source_start_time,
                    raw.google_data_point_id,
                    raw.id,
                )
            )
        pulse = kind == "heart-rate"
        for offset, candidates in _candidate_days(kind, rows, starts, stops):
            day = first + timedelta(days=offset)
            stream = boundary.StreamKey(
                day,
                query.timezone,
                GOOGLE,
                "heart_rate" if pulse else "steps",
                source,
                ("linear_sample_interpolation:" if pulse else "interval_rate:") + method,
                "physical_seconds",
                "bpm" if pulse else "count/s",
                "linear_sample_interpolation/1" if pulse else "interval_rate/1",
            )
            admission = _IntradayAdmission(builder, stream) if builder is not None else None
            captured = {"admission": admission} if admission is not None else {}
            left, stop, plan, reasons = _day_plan(
                kind, candidates, day, query.timezone, budget, **captured
            )
            plans.append((kind, source, method, rows[0], day, left, stop, plan, reasons, admission))
    return plans


def intraday_interval(
    kind: str, start: datetime | None, end: datetime | None
) -> tuple[datetime, datetime | None] | None:
    """A heart-rate sample's time, or an interval's positive bounds; ``None`` (never a candidate
    in any window) otherwise."""
    a, b = as_utc(start), as_utc(end)
    if a is None or (kind != "heart-rate" and (b is None or b <= a)):
        return None
    return a, b


def _candidate_days(
    kind: str,
    rows: list[RawHealthData],
    starts: tuple[datetime, ...],
    stops: tuple[datetime, ...],
):
    # Index each selected record once. Two events per record keep memory bounded
    # even for long intervals; evidence amplification is charged by _day_plan.
    events: dict[int, list[tuple[int, _Candidate | None]]] = defaultdict(list)
    margin = timedelta(seconds=MAX_HEART_GAP_SECONDS)
    for order, raw in enumerate(rows):
        interval = intraday_interval(kind, raw.source_start_time, raw.source_end_time)
        if interval is None:
            continue
        a, b = interval
        if kind == "heart-rate":
            # left - 300 <= sample < stop + 300 (inclusive on the left only).
            # Reject distant read-window neighbors before shifting a timestamp
            # that could be at datetime.min. Query bounds already allow this margin.
            if not starts[0] - margin <= a < stops[-1] + margin:
                continue
            first = bisect_right(stops, a - margin)
            stop = bisect_right(starts, a + margin)
        elif b is not None:  # always, for an interval kind (intraday_interval)
            first, stop = bisect_right(stops, a), bisect_left(starts, b)
        else:
            continue
        if first >= stop:
            continue
        payload = payload_for(RecordType(kind), raw.raw_json)
        value, field, codes = _intraday_measurement(kind, payload, exact_steps=True)
        events[first].append((order, _Candidate(raw, a, b, value, field, codes)))
        events[stop].append((order, None))

    active: OrderedDict[int, _Candidate] = OrderedDict()
    for first, stop in pairwise(sorted(events)):
        for order, candidate in events[first]:
            if candidate is None:
                del active[order]
            else:
                active[order] = candidate
        if not active:
            continue
        # Restore input order for evidence, statistics and floating-point sums.
        # Reuse it until membership changes; skip empty date ranges altogether.
        candidates = [active[order] for order in sorted(active)]
        for offset in range(first, stop):
            yield offset, candidates


def intraday_summaries(
    inputs: Inputs,
    query: ArchiveQuery,
    *,
    max_summaries: int,
    builder: boundary.AdmissionBuilder | None = None,
) -> list[Intraday]:
    # Finish the whole-query preflight before producing any cells, evidence dicts
    # or models. A small page never hides work or truncates scientific evidence.
    # Steps are always staged in a private builder (adopted by an external receiver only
    # after success): their sample statistics come from its sealed intraday members.
    staged = builder.fork() if builder is not None else boundary.AdmissionBuilder()
    plans = _intraday_plans(inputs, query, IntradayBudget(max_summaries), builder=staged)
    book = staged.seal()
    try:
        # The handed-out book must be the seal's own record, whole.
        boundary.daily_admission.check_sealed(book, staged.sealed)
    except boundary.daily_admission.InconsistentBook:
        raise BudgetError("inputs_changed_retry") from None
    results = []
    for kind, source, method, raw, day, left, stop, plan, reasons, admission in plans:
        stream = admission.stream if admission is not None and kind == "steps" else None
        if admission is not None and kind == "steps":
            _activate(book, admission, plan, day)
        elif admission is not None:
            _activate_pulse(book, admission, plan, (left, stop), reasons)
        observations = []
        for args in plan.observations:
            observations.append(evidence(*args))
        cells, duration, supported, conflict, gap, mean = (
            _step_cells(plan, left, stop) if kind == "steps" else _pulse_cells(plan, left, stop)
        )
        if conflict:
            reasons.append("overlapping_intervals")
        if supported and mean is None:
            reasons.append("numeric_overflow:time_weighted_mean")
        stats = statistics(
            _admitted_counts(book, stream)
            if stream is not None
            else [
                r["value"] for r in observations if r["value"] is not None and r["date"] == str(day)
            ]
        )
        reasons.extend(statistics_reasons(stats))
        reasons.extend(code for row in observations for code in row["reason_codes"])
        results.append(
            Intraday(
                metric=kind,
                source=source,
                method_details=method_details(
                    payload_for(RecordType(kind), raw.raw_json),
                    raw.raw_json.get("dataSource"),
                ),
                definition=(
                    "linear_sample_interpolation:" if kind == "heart-rate" else "interval_rate:"
                )
                + method,
                unit="bpm" if kind == "heart-rate" else "count/s",
                time_basis="physical_seconds",
                date=str(day),
                day_seconds=duration,
                supported_seconds=supported,
                gap_seconds=gap,
                conflict_seconds=conflict,
                cells=cells,
                time_weighted_mean=mean,
                statistics=stats,
                statistics_unit="bpm" if kind == "heart-rate" else "count",
                statistics_basis="samples_inside_day"
                if kind == "heart-rate"
                else "source_interval_counts",
                evidence=observations,
                reason_codes=sorted(set(reasons)),
            )
        )
    if builder is not None:
        builder.adopt(staged)
    return results


def _admitted_counts(book: boundary.AdmissionBook, stream: boundary.StreamKey) -> list[float]:
    """The source counts of the stream's admitted intraday members, once per admitted
    source occurrence: a diagnostic (an unrepresentable rate, a rejected count) is no
    sample, whatever its displayed context. The slice was checked by ``_activate``."""
    reduction = book.reductions[stream, "intraday", None]
    return [float(member.source_operand) for member in reduction.members]


def _activate(
    book: boundary.AdmissionBook,
    admission: "_IntradayAdmission",
    plan: CellPlan,
    day: date,
) -> None:
    """A day's step cells and evidence from its sealed intraday slice only: the slice must
    hold exactly the offered terms in order (a promised slice missing at the handoff is a
    changed seal, never an empty one); each term activates its reservation with its own
    clipped span, exact rate and displayed context."""
    terms = _sealed_terms(book, admission)
    for key, raw in admission.offered:
        term = terms[key]
        context = term.observation
        clipped = cast(tuple[datetime, datetime], context["clipped"])
        codes = term.reasons if isinstance(term, boundary.Diagnostic) else ()
        rate = cast(Fraction, term.details["rate"]) if isinstance(term, boundary.Member) else None
        if isinstance(term, boundary.Member) and term.clipped != clipped:
            raise BudgetError("inputs_changed_retry")
        shown = cast(float | None, context["shown"])
        observation = (raw, day, shown, str(context["field"]), tuple(codes))
        plan.activate(observation, clipped, rate)


def _sealed_terms(book: boundary.AdmissionBook, admission: "_IntradayAdmission") -> dict:
    """The stream's sealed intraday slice, which must hold exactly the offered terms in
    order: a promised slice missing at the handoff is a changed seal, never empty."""
    expected = [key for key, _ in admission.offered]
    if not expected:
        return {}
    sealed = book.streams.get(admission.stream)
    reduction = book.reductions.get((admission.stream, "intraday", None))
    if sealed is None or reduction is None or list(sealed.order) != expected:
        raise BudgetError("inputs_changed_retry")
    terms = {term.key: term for term in (*reduction.members, *reduction.diagnostics)}
    if len(terms) != len(expected) or set(terms) != set(expected):
        raise BudgetError("inputs_changed_retry")
    return terms


def _activate_pulse(
    book: boundary.AdmissionBook,
    admission: "_IntradayAdmission",
    plan: CellPlan,
    window: tuple[datetime, datetime],
    reasons: list[str],
) -> None:
    """A day's pulse evidence and samples from its sealed slice only, then pulse's own
    interpolation, interruption and conflict rules over those samples."""
    terms = _sealed_terms(book, admission)
    samples = []
    for key, raw in admission.offered:
        term = terms[key]
        context = term.observation
        shown = cast(float | None, context["shown"])
        if isinstance(term, boundary.Member) and Fraction(shown or 0) != term.operand:
            raise BudgetError("inputs_changed_retry")
        codes = term.reasons if isinstance(term, boundary.Diagnostic) else ()
        sample_day = cast(date, context["day"])
        plan.activate_observation((raw, sample_day, shown, str(context["field"]), tuple(codes)))
        samples.append((cast(datetime, context["at"]), shown))
    _interpolate_samples(samples, *window, plan, reasons)


def _step_cells(plan: CellPlan, left: datetime, stop: datetime):
    cells = []
    supported = conflict = 0
    weighted = Fraction()
    for a, b, state, rate in plan.cells():
        micros = microseconds(b - a)
        if isinstance(rate, Fraction):
            supported += micros
            weighted += rate * micros
        if state == "conflict":
            conflict += micros
        cells.append(
            dict(
                start=a.isoformat(),
                end=b.isoformat(),
                state=state,
                value=float(rate) if rate is not None else None,
            )
        )
    duration = microseconds(stop - left)
    mean = publish_ratio(weighted / supported) if supported else None
    return (
        cells,
        duration / 1_000_000,
        supported / 1_000_000,
        conflict / 1_000_000,
        (duration - supported - conflict) / 1_000_000,
        mean,
    )


def _pulse_cells(plan: CellPlan, left: datetime, stop: datetime):
    cells, supported, conflict, weighted = [], 0.0, 0.0, 0.0
    weights = []
    for a, b, state, value in plan.cells():
        seconds = (b - a).total_seconds()
        if value is not None:
            supported += seconds
            weighted += value * seconds
            weights.append((value, seconds))
        if state == "conflict":
            conflict += seconds
        cells.append(dict(start=a.isoformat(), end=b.isoformat(), state=state, value=value))
    duration = (stop - left).total_seconds()
    mean = (
        finite_calculation(
            weighted / supported,
            lambda: (
                sum((Fraction(v) * Fraction(s) for v, s in weights), Fraction())
                / Fraction(supported)
            ),
        )
        if supported
        else None
    )
    return cells, duration, supported, conflict, duration - supported - conflict, mean


def _intraday_measurement(
    kind: str, payload: dict, *, exact_steps: bool = False
) -> tuple[float | Decimal | None, str, list[str]]:
    """Select a parsed field before checking whether it is a usable measurement.

    Match the current step and heart readers. Missing, unreadable and boolean
    fields can fall through. For steps, a negative count can also fall through.
    Nonfinite values and overflow keep their existing numeric barrier.
    Keep null evidence for an invalid value; heart samples must still interrupt
    interpolation, while step intervals must not become supported movement.
    """
    if kind == "steps":
        fields = DAILY_STEP_FIELDS
        _, parsed = daily_steps(payload)
    else:
        fields = ("beatsPerMinute", "bpm", "value")
        parsed = first_number(payload, fields, parse=number)
        # Keep a null pulse sample to interrupt interpolation on both sides.
        if parsed is not None and parsed.is_finite() and parsed < 0:
            parsed = None
    value = parsed if kind == "steps" and exact_steps else finite(parsed)
    codes = ["unsupported_or_missing_value"] if value is None else []
    # Preserve the canonical evidence field, including when an alias supplies zero.
    return value, fields[0], codes


def _step_rate(
    value: float | Decimal | None, included: int, duration: int
) -> tuple[Fraction | None, str | None]:
    if value is None:
        return None, None
    count = Fraction(value)
    if admitted_step_share((count, included, duration)) is None:
        return None, "numeric_overflow:interval_allocation"
    rate = count * 1_000_000 / duration
    if publish_ratio(rate) is None:
        return None, "numeric_overflow:interval_rate"
    return rate, None


@dataclass(frozen=True)
class _IntradayAdmission:
    """One day's step stream: its offers in order (each term's key bound to its raw row),
    registered independently of the seal that must later hold exactly these terms."""

    builder: boundary.AdmissionBuilder
    stream: boundary.StreamKey
    offered: list[tuple[boundary.TermKey, RawHealthData]] = field(default_factory=list)

    def offer(
        self,
        candidate: _Candidate,
        span: boundary.Span,
        clipped: boundary.Span,
        rate: Fraction | None,
        codes: list[str],
    ) -> None:
        raw = candidate.raw
        witness = raw_reference("google", raw.id, raw.payload_hash)
        if witness is None:
            raise ValueError("missing_admission_origin")
        origin = boundary.Origin(
            RawHealthData.__tablename__,
            str(raw.id),
            raw.payload_hash,
            raw.google_data_point_id,
            witness,
        )
        payload = payload_for(RecordType("steps"), raw.raw_json)
        alias, _ = daily_steps(payload)
        metadata = raw.raw_json.get("dataSource")
        key = boundary.TermKey(origin, alias or candidate.field, method_key(payload, metadata), 0)
        details = method_details(payload, metadata, retained=True)
        self.builder.describe(self.stream, metadata, None)
        # The displayed context travels with the term: evidence is rendered from the seal.
        shown = float(candidate.value) if candidate.value is not None else None
        if shown == 0:
            shown = 0.0
        if rate is None and "numeric_overflow:interval_rate" not in codes:
            shown = None
        shown_context = {"shown": shown, "field": candidate.field, "clipped": clipped}
        if rate is None or candidate.value is None:
            term = boundary.Diagnostic(
                key, tuple(codes), {"value": None, **shown_context}, details, "intraday"
            )
        else:
            count = Fraction(candidate.value)
            included, duration = (
                microseconds(clipped[1] - clipped[0]),
                microseconds(span[1] - span[0]),
            )
            term = boundary.Member(
                key,
                "steps",
                count * included / duration,
                count,
                span,
                clipped,
                (origin,),
                False,
                None,
                None,
                True,
                (),
                details | {"rate": rate},
                {"value": float(count), **shown_context},
            )
        self.builder.offer(self.stream, term)
        self.offered.append((key, raw))

    def offer_sample(
        self, candidate: _Candidate, day: date, shown: float | None, codes: list[str]
    ) -> None:
        """One pulse sample with its displayed context (its own day, time and field); a
        null sample is a diagnostic that still interrupts interpolation."""
        raw = candidate.raw
        witness = raw_reference("google", raw.id, raw.payload_hash)
        if witness is None:
            raise ValueError("missing_admission_origin")
        origin = boundary.Origin(
            RawHealthData.__tablename__,
            str(raw.id),
            raw.payload_hash,
            raw.google_data_point_id,
            witness,
        )
        payload = payload_for(RecordType("heart-rate"), raw.raw_json)
        metadata = raw.raw_json.get("dataSource")
        key = boundary.TermKey(origin, candidate.field, method_key(payload, metadata), 0)
        details = method_details(payload, metadata, retained=True)
        context = {"value": shown, "shown": shown, "field": candidate.field}
        context |= {"day": day, "at": candidate.start}
        self.builder.describe(self.stream, metadata, None)
        if shown is None:
            term = boundary.Diagnostic(key, tuple(codes), context, details, "intraday")
        else:
            exact = Fraction(shown)
            term = boundary.Member(
                key,
                "summary",
                exact,
                exact,
                None,
                None,
                (origin,),
                False,
                None,
                None,
                True,
                (),
                details,
                context,
            )
        self.builder.offer(self.stream, term)
        self.offered.append((key, raw))


def _day_plan(
    kind: str,
    rows: list[_Candidate],
    day: date,
    timezone: str,
    budget: IntradayBudget,
    *,
    admission: _IntradayAdmission | None = None,
):
    left, stop = bounds(day, timezone)
    plan, samples = CellPlan(left, stop, budget), []
    reasons = ["coverage_is_not_retrieval_completeness"]
    for candidate in rows:
        raw, a, b = candidate.raw, candidate.start, candidate.end
        value, field, codes = candidate.value, candidate.field, list(candidate.codes)
        shown = float(value) if value is not None else None
        if kind == "steps" and shown == 0:
            shown = 0.0
        if kind == "heart-rate" and admission is not None:
            # Reserved now; observed and interpolated only from the sealed samples.
            plan.reserve_observation()
            admission.offer_sample(candidate, a.astimezone(ZoneInfo(timezone)).date(), shown, codes)
        elif kind == "heart-rate":
            plan.observe(raw, a.astimezone(ZoneInfo(timezone)).date(), shown, field, codes)
            samples.append((a, shown))
        elif b is not None and admission is not None:
            start, end = max(a, left), min(b, stop)
            rate, rejection = _step_rate(value, microseconds(end - start), microseconds(b - a))
            if rejection is not None:
                codes.append(rejection)
            reasons.extend(codes)
            # Reserved now, activated only from the sealed term (``_activate``).
            plan.reserve(start, end)
            admission.offer(candidate, (a, b), (start, end), rate, codes)
    if kind == "heart-rate":
        if admission is None:
            _interpolate_samples(samples, left, stop, plan, reasons)
    else:
        reasons += [
            "uniform_interval_allocation_estimate",
            "exact_movement_bursts_unavailable",
        ]
    return left, stop, plan, reasons


def _interpolate_samples(
    samples: list[tuple[datetime, float | None]],
    left: datetime,
    stop: datetime,
    plan: CellPlan,
    reasons: list[str],
) -> None:
    reasons += [
        "interpolated_between_samples_only",
        "no_extrapolation",
        "max_interpolation_gap_300_seconds",
    ]
    # Conflicting same-time samples block interpolation on both sides.
    by_time = defaultdict(list)
    for stamp, value in samples:
        by_time[stamp].append(value)
    if any(len(set(values)) > 1 for values in by_time.values()):
        reasons.append("conflicting_same_time_samples")
    points = [
        (stamp, values[0] if len(set(values)) == 1 else None)
        for stamp, values in sorted(by_time.items())
    ]
    for (a, x), (b, y) in pairwise(points):
        if (
            0 < (b - a).total_seconds() <= MAX_HEART_GAP_SECONDS
            and x is not None
            and y is not None
            and a < stop
            and b > left
        ):
            p, q = max(a, left), min(b, stop)
            # Integrate the linear segment on the actual clipped interval.
            mean = (
                x
                + (y - x)
                * (((p - a).total_seconds() + (q - a).total_seconds()) / 2)
                / (b - a).total_seconds()
            )
            elapsed = ((p - a).total_seconds() + (q - a).total_seconds()) / 2
            mean = finite_calculation(
                mean,
                lambda x=x, y=y, elapsed=elapsed, a=a, b=b: (
                    Fraction(x)
                    + (Fraction(y) - Fraction(x))
                    * Fraction(elapsed)
                    / Fraction((b - a).total_seconds())
                ),
            )
            if mean is None:
                reasons.append("numeric_overflow:interpolation")
            plan.add_span(p, q, mean)
