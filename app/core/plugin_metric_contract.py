"""Metric result envelopes, verified receipt selection and persisted history values."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from types import MappingProxyType
from typing import Literal

from app.core.plugin_evidence_codec import (
    HEX64,
    MAX_EXACT_INTEGER,
    REF,
    WireError,
    WireValue,
    binary64,
    canonical_digest,
    decode_json,
    encode_json,
    number_atom,
    read_schema,
    sorted_unique,
    window_key,
    wire_data,
)
from app.core.plugin_health_contract import (
    CivilWindow,
    Coverage,
    CoverageRead,
    Definition,
    Evidence,
    HealthMetric,
    Invocation,
    Member,
    Policy,
    ReaderSelection,
    ReceiptLedger,
    ReceiptRead,
    Ref,
    ResultCode,
    Scope,
    Selection,
    SelectionGroup,
    Unit,
    check_coverage_groups,
    check_evidence,
    check_measure,
    check_member,
    check_policy,
    check_selection_method,
    evidence_for,
    instant_us,
    member_digest,
    parse_instant,
)

MAX_REFS = 64
MAX_MEMBERS = 16
MAX_PARAMETERS = 16
MAX_HISTORY_ROWS = 64
RESULT_BYTES = 64 * 1024
HISTORY_BYTES = 256 * 1024
SUMMARY_BYTES = 64 * 1024
MAX_HISTORY_ID = 2**63 - 1
_PARAMETER = re.compile(r"[a-z][a-z0-9_]{0,47}")
_CURSOR = re.compile(r"[1-9][0-9]{0,19}")
ParamMap = Mapping[str, bool | int | float]
HistoryDetail = Literal["full", "summary"]
HistoryErrorCode = Literal[
    "invalid_window",
    "invalid_cursor",
    "invalid_ref",
    "mixed_definition",
    "metric_input_budget",
    "metric_output_budget",
    "invalid_metric_result",
    "history_quota",
    "history_busy",
    "result_conflict",
    "health_declaration_required",
    "read_context_unavailable",
    "plugin_unavailable",
    "runtime_capacity",
    "callback_timeout",
]
HistoryMissing = ResultCode | Literal["plugin_reported_missing"]
HistoryUncertainty = ResultCode | Literal["plugin_reported_uncertainty"]


class MetricHistoryError(ValueError):
    def __init__(self, code: HistoryErrorCode):
        self.code: HistoryErrorCode = read_schema(HistoryErrorCode, code)
        super().__init__(self.code)


def _parameters(value: ParamMap) -> ParamMap:
    if len(value) > MAX_PARAMETERS:
        raise WireError("invalid_wire")
    result: dict[str, bool | int | float] = {}
    for key, item in value.items():
        if type(key) is not str or not _PARAMETER.fullmatch(key):
            raise WireError("invalid_wire")
        if type(item) is bool:
            result[key] = item
        elif type(item) is float or (type(item) is int and abs(item) < MAX_EXACT_INTEGER):
            result[key] = binary64(item)
        else:
            raise WireError("invalid_wire")
    return MappingProxyType(result)


def _checked_code(value: str | None) -> ResultCode | None:
    return read_schema(ResultCode | None, value)


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedResult(WireValue):
    schema: Literal[1]
    value: float | None
    inputs: tuple[Ref, ...]
    parameters: ParamMap
    missing_reason: ResultCode | None
    uncertainty: ResultCode | None

    def __post_init__(self) -> None:
        if type(self.schema) is not int or self.schema != 1:
            raise MetricHistoryError("invalid_metric_result")
        if type(self.inputs) not in (list, tuple) or len(self.inputs) > MAX_REFS:
            raise MetricHistoryError("invalid_ref")
        if any(type(ref) is not str or not REF.fullmatch(ref) for ref in self.inputs):
            raise MetricHistoryError("invalid_ref")
        try:
            value = None if self.value is None else binary64(self.value)
            missing = _checked_code(self.missing_reason)
            _checked_code(self.uncertainty)
            if value is None and missing is None:
                raise WireError("invalid_wire")
            if type(self.parameters) not in (dict, MappingProxyType):
                raise WireError("invalid_wire")
            object.__setattr__(self, "parameters", _parameters(self.parameters))
        except WireError:
            raise MetricHistoryError("invalid_metric_result") from None
        object.__setattr__(self, "value", value)
        object.__setattr__(self, "inputs", tuple(self.inputs))


def prepare_result(
    *,
    value: int | float | None,
    inputs: tuple[Ref, ...],
    parameters: ParamMap,
    missing_reason: ResultCode | None = None,
    uncertainty: ResultCode | None = None,
) -> PreparedResult:
    return PreparedResult(
        schema=1,
        value=value,
        inputs=inputs,
        parameters=parameters,
        missing_reason=missing_reason,
        uncertainty=uncertainty,
    )


def _wire_error(exc: WireError) -> MetricHistoryError:
    return MetricHistoryError(
        "metric_output_budget" if str(exc) == "metric_output_budget" else "invalid_metric_result"
    )


def _read_prepared(raw: object) -> PreparedResult:
    if type(raw) is dict and type(raw.get("inputs")) is list:
        refs = raw["inputs"]
        if len(refs) > MAX_REFS or any(
            type(ref) is not str or not REF.fullmatch(ref) for ref in refs
        ):
            raise MetricHistoryError("invalid_ref")
    return read_schema(PreparedResult, raw)


def decode_prepared(data: bytes | str) -> PreparedResult:
    try:
        return _read_prepared(decode_json(data, limit=RESULT_BYTES))
    except WireError as exc:
        raise _wire_error(exc) from None


def encode_prepared(value: PreparedResult) -> bytes:
    try:
        checked = _read_prepared(wire_data(value, limit=RESULT_BYTES))
        return encode_json(checked, limit=RESULT_BYTES)
    except WireError as exc:
        raise _wire_error(exc) from None


@dataclass(frozen=True, slots=True)
class MemberGroup(WireValue):
    selected: Selection | ReaderSelection | None
    definition: Definition | None
    method_version: str | None
    unit: Unit
    count: int
    digest: str


@dataclass(frozen=True, slots=True)
class ReadSelection(WireValue):
    query: Literal["daily", "sleep_sessions", "coverage"]
    metric: HealthMetric
    window: CivilWindow
    scope: Scope
    policy: Policy
    coverage: Coverage
    selections: tuple[SelectionGroup, ...]
    groups: tuple[MemberGroup, ...]
    cutoff_at: str
    selection_mode: Literal["full_query", "subset"]
    total: int
    delivered: int
    selected: int


@dataclass(frozen=True, slots=True)
class InputManifest(WireValue):
    state: Literal["host_read", "declared"]
    count: int
    digest: str
    members: tuple[Member, ...]
    complete: bool


@dataclass(frozen=True, slots=True)
class UnknownCoverage(WireValue):
    kind: Literal["unknown"] = "unknown"


@dataclass(frozen=True, slots=True)
class HistoryCoverage(WireValue):
    reads: tuple[Coverage, ...]


@dataclass(frozen=True, slots=True)
class MetricIdentity(WireValue):
    plugin_id: str
    owner_key: str
    local_id: str
    window_start_us: int
    window_stop_us: int
    timezone: str
    plugin_version: str
    release_kind: Literal["archive", "dev_tree"]
    release_digest: str
    method_version: str
    unit: str


@dataclass(frozen=True, slots=True)
class ResolvedResult(WireValue):
    value: float | None
    parameters: ParamMap
    missing_reason: ResultCode | None
    uncertainty: ResultCode | None
    inputs: InputManifest
    evidence: Evidence
    coverage: HistoryCoverage
    selection: tuple[ReadSelection, ...]
    cutoff_us: int
    input_digest: str
    result_digest: str


def input_manifest(members: Sequence[Member]) -> InputManifest:
    unique = {member_digest(member): member for member in members}
    keys = sorted_unique(unique)
    return InputManifest(
        "host_read",
        len(keys),
        canonical_digest("set", keys),
        tuple(unique[key] for key in keys[:MAX_MEMBERS]),
        len(keys) <= MAX_MEMBERS,
    )


type GroupIdentity = tuple[Selection | None, Definition | None, str | None, Unit]


def _group_identity(group: Member | MemberGroup | SelectionGroup) -> GroupIdentity:
    return group.selected, group.definition, group.method_version, group.unit


def _groups(members: Sequence[Member]) -> tuple[MemberGroup, ...]:
    groups: dict[GroupIdentity, set[str]] = {}
    for member in members:
        groups.setdefault(_group_identity(member), set()).add(member_digest(member))
    return tuple(
        sorted(
            (
                MemberGroup(*key, len(ids), canonical_digest("set", sorted_unique(ids)))
                for key, ids in groups.items()
            ),
            key=encode_json,
        )
    )


def _read_selection(read: ReceiptRead, indexes: set[int | None]) -> ReadSelection:
    response = read.response
    coverage_only = isinstance(response, CoverageRead)
    full = None in indexes
    chosen = (
        read.members
        if full
        else tuple(member for i, member in enumerate(read.members) if i in indexes)
    )
    return ReadSelection(
        "coverage"
        if coverage_only
        else "sleep_sessions"
        if response.metric == "sleep_sessions"
        else "daily",
        response.metric,
        response.window,
        response.scope,
        response.policy,
        response.coverage,
        response.selections if isinstance(response, CoverageRead) else (),
        _groups(chosen),
        response.cutoff_at,
        "full_query" if full else "subset",
        len(read.members),
        len(read.members),
        len(chosen),
    )


def _lookup(
    result: PreparedResult,
    ledger: ReceiptLedger,
    invocation: Invocation,
) -> list[tuple[ReceiptRead, set[int | None]]]:
    reads: dict[Ref, tuple[ReceiptRead, set[int | None]]] = {}
    if ledger.invocation != invocation or invocation.context != "metric" or ledger.closed:
        raise MetricHistoryError("invalid_ref")
    if ledger.failure is not None:
        raise MetricHistoryError(ledger.failure)
    for ref in result.inputs:
        resolved = ledger.lookup(ref, invocation=invocation)
        if resolved is None:
            raise MetricHistoryError("invalid_ref")
        read, index = resolved
        _, indexes = reads.setdefault(read.response.ref, (read, set()))
        indexes.add(index)
    return list(reads.values())


def input_digest(
    identity: MetricIdentity,
    parameters: ParamMap,
    manifest: InputManifest,
    selection: Sequence[ReadSelection],
) -> str:
    def selection_key(read: ReadSelection) -> str:
        data = wire_data(read)
        del data["cutoff_at"], data["delivered"]
        return canonical_digest("member", data)

    return canonical_digest(
        "input",
        {
            "identity": identity,
            "parameters": {
                key: value if type(value) is bool else number_atom(value)
                for key, value in parameters.items()
            },
            "read_contract": 1,
            "members": (manifest.count, manifest.digest),
            "selection": sorted_unique(selection_key(read) for read in selection),
        },
    )


def result_digest(
    value: int | float | None,
    unit: str,
    method_version: str,
    missing_reason: str | None,
    uncertainty: str | None,
) -> str:
    return canonical_digest(
        "result", (number_atom(value), unit, method_version, missing_reason, uncertainty)
    )


def resolve_result(
    raw: PreparedResult | Mapping | bytes | str,
    *,
    ledger: ReceiptLedger,
    invocation: Invocation,
    identity: MetricIdentity,
) -> ResolvedResult:
    """Revalidate the callback's envelope and resolve it using the invocation's own ledger."""
    if isinstance(raw, (bytes, str)):
        result = decode_prepared(raw)
    else:
        try:
            result = _read_prepared(wire_data(raw, limit=RESULT_BYTES))
        except WireError as exc:
            raise _wire_error(exc) from None
    reads = _lookup(result, ledger, invocation)
    if not reads:
        raise MetricHistoryError("invalid_ref")
    if identity.plugin_id != invocation.owner or (
        invocation.metric_bounds is None
        or (identity.window_start_us, identity.window_stop_us)
        != tuple(instant_us(boundary) for boundary in invocation.metric_bounds)
    ):
        raise MetricHistoryError("invalid_ref")
    try:
        return _resolve(result, identity, reads)
    except WireError as exc:
        raise _wire_error(exc) from None


def _resolve(
    result: PreparedResult,
    identity: MetricIdentity,
    reads: Sequence[tuple[ReceiptRead, set[int | None]]],
) -> ResolvedResult:
    selection = tuple(
        sorted((_read_selection(read, indexes) for read, indexes in reads), key=encode_json)
    )
    chosen = [
        (member, ids)
        for read, indexes in reads
        for i, (member, ids) in enumerate(zip(read.members, read.evidence_ids, strict=True))
        if None in indexes or i in indexes
    ]
    manifest = input_manifest([member for member, _ in chosen])
    evidence = evidence_for(key for _, ids in chosen for key in ids)
    if result.value is not None or result.missing_reason != "mixed_definition":
        for metric in ("hrv_ms", "spo2"):
            definitions = {
                member.definition
                for member, _ in chosen
                if member.metric == metric and member.definition is not None
            }
            if len(definitions) > 1:
                raise MetricHistoryError("mixed_definition")
    if result.value is not None and not evidence.count:
        raise MetricHistoryError("invalid_metric_result")
    cutoff_us = max(instant_us(parse_instant(read.cutoff_at)) for read in selection)
    return ResolvedResult(
        result.value,
        result.parameters,
        result.missing_reason,
        result.uncertainty,
        manifest,
        evidence,
        HistoryCoverage(tuple(read.coverage for read in selection)),
        selection,
        cutoff_us,
        input_digest(identity, result.parameters, manifest, selection),
        result_digest(
            result.value,
            identity.unit,
            identity.method_version,
            result.missing_reason,
            result.uncertainty,
        ),
    )


def declared_evidence(ids: Sequence[str]) -> Evidence:
    return evidence_for("declared." + canonical_digest("raw", key) for key in ids)


def declared_input_digest(invocation_id: str, evidence: Evidence) -> str:
    return canonical_digest("input", ("declared", invocation_id, evidence.digest))


def reported_code(value: str | None, *, uncertainty: bool = False) -> str | None:
    try:
        return _checked_code(value)
    except WireError:
        return "plugin_reported_uncertainty" if uncertainty else "plugin_reported_missing"


def parse_history_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    if type(cursor) is not str or not _CURSOR.fullmatch(cursor) or int(cursor) > MAX_HISTORY_ID:
        raise MetricHistoryError("invalid_cursor")
    return int(cursor)


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryItem(WireValue):
    id: int
    plugin_id: str
    local_id: str
    owner_key: str
    owner_kind: Literal["development", "installed"]
    result_version: int
    format_version: Literal[1]
    read_contract: Literal[1] | None
    plugin_version: str
    release_kind: Literal["archive", "dev_tree"]
    release_digest: str
    method_version: str
    unit: str
    parameters: ParamMap | None
    window_start_us: int
    window_stop_us: int
    timezone: str
    window_key: str
    provenance: Literal["host_read", "declared"]
    cutoff_basis: Literal["read_snapshot", "invocation_start"]
    cutoff_us: int
    produced_us: int
    inputs: InputManifest
    evidence: Evidence
    coverage: HistoryCoverage | UnknownCoverage
    selection: tuple[ReadSelection, ...] | None
    input_digest: str
    result_digest: str
    value: float | None
    missing_reason: HistoryMissing | None
    uncertainty: HistoryUncertainty | None

    def __post_init__(self) -> None:
        WireValue.__post_init__(self)
        if self.parameters is not None:
            object.__setattr__(self, "parameters", _parameters(self.parameters))
        if self.value is not None:
            object.__setattr__(self, "value", binary64(self.value))


@dataclass(frozen=True, slots=True)
class HistoryPage(WireValue):
    format_version: Literal[1]
    items: tuple[HistoryItem, ...]
    next_cursor: str | None


def _check_item(item: HistoryItem) -> None:
    check_evidence(item.evidence)
    manifest = item.inputs
    keys = tuple(member_digest(member) for member in manifest.members)
    if (
        not 0 < item.id <= MAX_HISTORY_ID
        or item.result_version < 1
        or item.window_start_us >= item.window_stop_us
        or (item.value is None and item.missing_reason is None)
        or (item.value is not None and not item.evidence.count)
        or item.window_key != window_key(item.window_start_us, item.window_stop_us, item.timezone)
        or manifest.state != item.provenance
        or keys != sorted_unique(keys)
        or not len(keys) <= min(MAX_MEMBERS, manifest.count)
        or (
            manifest.complete
            and (len(keys) != manifest.count or canonical_digest("set", keys) != manifest.digest)
        )
        or any(
            not HEX64.fullmatch(digest)
            for digest in (
                item.owner_key,
                item.release_digest,
                item.input_digest,
                item.result_digest,
                manifest.digest,
            )
        )
    ):
        raise WireError("invalid_wire")
    host = item.provenance == "host_read"
    if host != (
        item.cutoff_basis == "read_snapshot"
        and item.read_contract == 1
        and item.selection is not None
        and item.parameters is not None
        and isinstance(item.coverage, HistoryCoverage)
        and item.coverage.reads == tuple(read.coverage for read in item.selection)
    ):
        raise WireError("invalid_wire")
    if not host and (
        item.cutoff_basis != "invocation_start"
        or item.read_contract is not None
        or item.selection is not None
        or item.parameters is not None
        or not isinstance(item.coverage, UnknownCoverage)
    ):
        raise WireError("invalid_wire")
    for member in manifest.members:
        check_member(member)
    _check_history_reads(item, keys)
    _check_history_witnesses(item)


def _read_context(read: ReadSelection | Member) -> tuple[HealthMetric, CivilWindow, Scope, Policy]:
    return read.metric, read.window, read.scope, read.policy


def _check_history_reads(item: HistoryItem, keys: tuple[str, ...]) -> None:
    manifest = item.inputs
    members = dict(zip(keys, manifest.members, strict=True))
    used: set[str] = set()
    matches: dict[tuple[tuple[str, ...], int], dict[str, tuple[str, ...]]] = {}
    for read in item.selection or ():
        check_policy(read.policy)
        groups = read.groups if read.query == "coverage" else (*read.groups, *read.selections)
        for group in groups:
            check_measure(read.metric, group.unit, group.definition, group.selected)
            check_selection_method(group.selected, group.method_version)
        chosen = None
        if manifest.complete:
            candidates = {
                key: member
                for key, member in members.items()
                if _read_context(member) == _read_context(read)
            }
            chosen = _check_read_groups(read, candidates, matches)
            used.update(chosen)
        if read.query == "coverage":
            _check_history_coverage_groups(
                read, None if chosen is None else tuple(members[key] for key in chosen)
            )
    if manifest.complete and used != members.keys():
        raise WireError("invalid_wire")


def _check_read_groups(
    read: ReadSelection,
    members: dict[str, Member],
    matches: dict[tuple[tuple[str, ...], int], dict[str, tuple[str, ...]]],
) -> set[str]:
    used: set[str] = set()
    identities = {_group_identity(group) for group in read.groups}
    if len(identities) != len(read.groups):
        raise WireError("invalid_wire")
    for group in read.groups:
        identity = _group_identity(group)
        candidates = tuple(
            key for key, member in members.items() if _group_identity(member) == identity
        )
        if not 1 <= group.count <= len(candidates):
            raise WireError("invalid_wire")
        # Repeated reads can share a header and select different versions or subsets.
        # The complete manifest bounds this search to at most MAX_MEMBERS candidates.
        lookup = candidates, group.count
        if lookup not in matches:
            matches[lookup] = {
                canonical_digest("set", subset): subset
                for subset in combinations(candidates, group.count)
            }
        subset = matches[lookup].get(group.digest)
        if subset is None:
            raise WireError("invalid_wire")
        used.update(subset)
    if len(used) != read.selected:
        raise WireError("invalid_wire")
    return used


def _check_history_coverage_groups(read: ReadSelection, members: tuple[Member, ...] | None) -> None:
    check_coverage_groups(read.metric, read.coverage, read.selections)
    available = {
        _group_identity(group): group.count for group in read.groups if group.selected is not None
    }
    measured = {_group_identity(group): group.days for group in read.selections}
    if any(days > available.get(key, 0) for key, days in measured.items()):
        raise WireError("invalid_wire")
    if read.metric != "sleep_sessions" and measured != available:
        raise WireError("invalid_wire")
    if members is not None:
        dates: dict[GroupIdentity, set[str | None]] = {}
        for member in members:
            if member.value is not None:
                day = member.wake_date if read.metric == "sleep_sessions" else member.key
                dates.setdefault(_group_identity(member), set()).add(day)
        if measured != {key: len(days) for key, days in dates.items()}:
            raise WireError("invalid_wire")


def _has_measured_core(item: HistoryItem) -> bool:
    return any(
        group.selected is not None and not isinstance(group.selected, ReaderSelection)
        for read in item.selection or ()
        for group in (read.selections if read.query == "coverage" else read.groups)
        if read.query == "coverage" or read.metric != "sleep_sessions"
    ) or any(
        member.value is not None
        and member.selected is not None
        and not isinstance(member.selected, ReaderSelection)
        for member in item.inputs.members
    )


def _check_history_witnesses(item: HistoryItem) -> None:
    selections = {
        group.selected
        for read in item.selection or ()
        for group in read.groups
        if group.selected is not None
    }
    reader_selected = any(isinstance(selected, ReaderSelection) for selected in selections)
    reader_visible = any(key.startswith("reader.") for key in item.evidence.ids)
    if (reader_visible and not reader_selected) or (
        item.evidence.complete and reader_selected != reader_visible
    ):
        raise WireError("invalid_wire")
    if selections and all(isinstance(selected, ReaderSelection) for selected in selections):
        if any(not key.startswith("reader.") for key in item.evidence.ids):
            raise WireError("invalid_wire")
    if (
        item.evidence.complete
        and _has_measured_core(item)
        and all(key.startswith("reader.") for key in item.evidence.ids)
    ):
        raise WireError("invalid_wire")
    manifest = item.inputs
    if (
        item.provenance == "host_read"
        and manifest.complete
        and all(member.evidence.complete for member in manifest.members)
        and item.evidence
        != evidence_for(key for member in manifest.members for key in member.evidence.ids)
    ):
        raise WireError("invalid_wire")


def _history_limit(detail: HistoryDetail) -> int:
    if detail not in ("full", "summary"):
        raise MetricHistoryError("invalid_metric_result")
    return SUMMARY_BYTES if detail == "summary" else HISTORY_BYTES


def decode_history(data: bytes | str, *, detail: HistoryDetail = "full") -> HistoryPage:
    try:
        page = read_schema(HistoryPage, decode_json(data, limit=_history_limit(detail)))
        cursor = parse_history_cursor(page.next_cursor)
        ids = tuple(item.id for item in page.items)
        if (
            len(ids) > MAX_HISTORY_ROWS
            or ids != tuple(sorted(set(ids), reverse=True))
            or (cursor is not None and (not ids or ids[-1] != cursor))
        ):
            raise WireError("invalid_wire")
        for item in page.items:
            if detail == "summary" and (item.inputs.members or item.inputs.complete):
                raise WireError("invalid_wire")
            if detail == "full" and item.provenance == "host_read":
                if item.inputs.complete != (item.inputs.count <= MAX_MEMBERS) or len(
                    item.inputs.members
                ) != min(MAX_MEMBERS, item.inputs.count):
                    raise WireError("invalid_wire")
            _check_item(item)
        return page
    except WireError as exc:
        raise _wire_error(exc) from None


def encode_history(page: HistoryPage, *, detail: HistoryDetail = "full") -> bytes:
    try:
        data = encode_json(page, limit=_history_limit(detail))
    except WireError as exc:
        raise _wire_error(exc) from None
    decode_history(data, detail=detail)
    return data
