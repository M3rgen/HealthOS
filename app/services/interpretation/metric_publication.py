"""Translate validated publications and stored pages at the metric contract boundary."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

from app.core import plugin_metric_contract as contract
from app.core.plugin_evidence_codec import (
    WireError,
    binary64,
    encode_json,
    instant_us,
    read_schema,
    window_key,
    wire_data,
)
from app.core.plugin_health_contract import CivilWindow, Invocation, ReceiptLedger, window_bounds
from app.core.plugin_types import DEFAULT_BUDGETS, MetricResult, ReadWindow
from app.services import operations


@dataclass(frozen=True, slots=True)
class MetricRelease:
    owner: operations.metric_history_store.HistoryOwner
    owner_kind: Literal["installed", "development"]
    version: str
    kind: Literal["archive", "dev_tree"]
    digest: str
    generation: int


def civil_read_window(
    window: CivilWindow, *, days: int = DEFAULT_BUDGETS.metric_days
) -> ReadWindow:
    start, stop = window_bounds(window, now=datetime.now(UTC), days=days)
    return ReadWindow(start, stop, window.timezone)


def history_window_key(window: CivilWindow | None, *, days: int) -> str | None:
    if window is None:
        return None
    bounds = civil_read_window(window, days=days)
    return window_key(instant_us(bounds.start), instant_us(bounds.stop), bounds.timezone)


def _declared(result: MetricResult, invocation: Invocation, began: datetime) -> dict:
    # The original strings may be private. Persist references and digests only.
    value = binary64(result.value) if result.value is not None else None
    evidence = contract.declared_evidence(result.evidence)
    return {
        "read_contract": None,
        "provenance": "declared",
        "cutoff_basis": "invocation_start",
        "cutoff_us": instant_us(began),
        "parameters": None,
        "inputs": contract.InputManifest(
            "declared", evidence.count, evidence.digest, (), not evidence.count
        ),
        "evidence": evidence,
        "coverage": contract.UnknownCoverage(),
        "selection": None,
        "input_digest": contract.declared_input_digest(invocation.invocation_id, evidence),
        "result_digest": contract.result_digest(
            value, result.unit, result.method_version, result.missing_reason, result.uncertainty
        ),
        "value": value,
        "missing_reason": contract.reported_code(result.missing_reason),
        "uncertainty": contract.reported_code(result.uncertainty, uncertainty=True),
    }


def _host_read(result: contract.ResolvedResult) -> dict:
    return {
        "read_contract": 1,
        "provenance": "host_read",
        "cutoff_basis": "read_snapshot",
        "cutoff_us": result.cutoff_us,
        "parameters": result.parameters,
        "inputs": result.inputs,
        "evidence": result.evidence,
        "coverage": result.coverage,
        "selection": result.selection,
        "input_digest": result.input_digest,
        "result_digest": result.result_digest,
        "value": result.value,
        "missing_reason": result.missing_reason,
        "uncertainty": result.uncertainty,
    }


@dataclass(frozen=True, slots=True)
class Publication:
    release: MetricRelease
    identity: contract.MetricIdentity
    began: datetime
    ledger: ReceiptLedger

    def prepared(
        self, result: MetricResult | contract.ResolvedResult
    ) -> operations.metric_history_store.PreparedHistory:
        try:
            fields = (
                _declared(result, self.ledger.invocation, self.began)
                if isinstance(result, MetricResult)
                else _host_read(result)
            )
            return operations.metric_history_store.PreparedHistory(
                **asdict(self.identity),
                owner_kind=self.release.owner_kind,
                format_version=1,
                window_key=window_key(
                    self.identity.window_start_us,
                    self.identity.window_stop_us,
                    self.identity.timezone,
                ),
                **wire_data(fields),
            )
        except WireError as exc:
            code = (
                "metric_output_budget"
                if str(exc) == "metric_output_budget"
                else "invalid_metric_result"
            )
            raise contract.MetricHistoryError(code) from None


@dataclass(frozen=True, slots=True)
class HistoryQuery:
    metric: str
    window: str | None = None
    cursor: str | None = None
    detail: contract.HistoryDetail = "full"
    limit: int = 20


async def history_page(
    store_: operations.metric_history_store.MetricHistoryStore,
    owner: operations.metric_history_store.HistoryOwner,
    query: HistoryQuery,
) -> contract.HistoryPage:
    contract.parse_history_cursor(query.cursor)
    try:
        page = await store_.page(
            owner, query.metric, query.window, query.cursor, query.detail, query.limit
        )
        data = asdict(page)
        return contract.decode_history(
            encode_json(data, limit=contract.HISTORY_BYTES), detail=query.detail
        )
    except operations.metric_history_store.MetricHistoryError as exc:
        raise contract.MetricHistoryError(
            read_schema(contract.HistoryErrorCode, exc.code)
        ) from None
    except WireError as exc:
        code = (
            "metric_output_budget"
            if str(exc) == "metric_output_budget"
            else "invalid_metric_result"
        )
        raise contract.MetricHistoryError(code) from None
