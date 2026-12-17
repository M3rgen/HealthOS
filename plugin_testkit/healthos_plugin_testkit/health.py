"""Synthetic unified reads backed by the same wire and receipt validators as the host."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from app.core import plugin_sdk as sdk
from app.core.plugin_health_contract import (
    DAILY_METRICS,
    READER_DAILY_METHOD,
    Day,
    Invocation,
    ReaderOrigin,
    ReceiptLedger,
    ValidationBranch,
    instant_us,
    parse_instant,
    window_bounds,
)
from app.core.plugin_metric_contract import MetricIdentity, resolve_result
from app.services.interpretation.plugin_metrics import PluginMetricError, checked_result
from app.services.readers.health_evidence import (
    ReaderDailyValue,
    VerifiedDailyReader,
    build_reader_evidence,
)


@dataclass(frozen=True, slots=True)
class Fixture:
    response: sdk.Page | sdk.CoverageRead
    rows: tuple | None
    evidence_ids: tuple[tuple[str, ...], ...] | None
    validation_branches: tuple[ValidationBranch | None, ...] | None


class SyntheticHealth:
    def __init__(self):
        self.fixtures = {}

    def add(self, response, *, rows=None, evidence_ids=None, validation_branches=None):
        """Register a response by method, metric and civil window; refs are replaced on read."""
        coverage = isinstance(response, sdk.CoverageRead)
        self.fixtures[coverage, response.metric, response.window] = Fixture(
            response,
            tuple(rows) if rows is not None else None,
            tuple(tuple(ids) for ids in evidence_ids) if evidence_ids is not None else None,
            tuple(validation_branches) if validation_branches is not None else None,
        )

    @staticmethod
    def reader_day(
        origin: ReaderOrigin, observation: ReaderDailyValue, *, registration: VerifiedDailyReader
    ) -> Day:
        """Build a synthetic reader-backed day with a witness produced by the host."""
        selected, evidence = build_reader_evidence(origin, observation, registration=registration)
        return Day(
            observation.day.isoformat(),
            selected,
            observation.value,
            observation.unit,
            observation.definition,
            READER_DAILY_METHOD,
            None,
            evidence,
            "0" * 32,
        )

    def bind(self, invocation: Invocation, permission: str, *, budget=None, issued=None):
        return BoundHealth(self, ReceiptLedger(invocation), permission, budget, issued)


class BoundHealth:
    def __init__(self, data, ledger, permission, budget, issued=None):
        self.data, self.ledger, self.permission, self.budget = data, ledger, permission, budget
        # A read tool's call: what each read issued, checked against its result as the host does.
        self.issued = issued

    async def daily(self, metric, *, window, contract_version=1):
        if metric not in DAILY_METRICS:
            raise sdk.HealthReadError("unsupported_metric")
        return self.read(metric, window, contract_version)

    async def sleep_sessions(self, *, window, contract_version=1, include_roles=False):
        if type(include_roles) is not bool:
            raise sdk.HealthReadError("unsupported_contract")
        return self.read("sleep_sessions", window, contract_version, include_roles=include_roles)

    async def coverage(self, metric, *, window, contract_version=1):
        return self.read(metric, window, contract_version, coverage=True)

    def read(self, metric, window, contract_version, *, coverage=False, include_roles=False):
        if self.permission not in ("read", "write"):
            raise sdk.HealthReadError("health_declaration_required")
        window_bounds(window)
        fixture = self.data.fixtures.get((coverage, metric, window))
        now = parse_instant(fixture.response.cutoff_at) if fixture else datetime.now(UTC)
        self.ledger.request(
            window=window, now=now, metric=metric, contract_version=contract_version
        )
        if fixture is None:
            raise ValueError("no_health_fixture")
        response = fixture.response
        rows = fixture.rows
        if metric == "sleep_sessions" and isinstance(response, sdk.Page):
            if include_roles and any(row.role is None for row in response.rows):
                raise ValueError("no_health_fixture")
            if not include_roles:
                response = replace(
                    response,
                    rows=tuple(replace(row, role=None, main_by=None) for row in response.rows),
                )
        elif coverage and metric == "sleep_sessions" and rows is not None:
            rows = tuple(
                replace(row, role=None, main_by=None) if isinstance(row, sdk.Sleep) else row
                for row in rows
            )
        response = self.ledger.issue(
            response,
            reserved=True,
            rows=rows,
            evidence_ids=fixture.evidence_ids,
            validation_branches=fixture.validation_branches,
        )
        if self.budget is not None:
            try:
                self.budget.charge_response(
                    response, len(response.rows) if isinstance(response, sdk.Page) else 0
                )
            except PluginMetricError:
                raise sdk.HealthReadError("metric_input_budget") from None
        if self.issued is not None:
            self.issued.add(response)
        return response


def verify_metric(raw, *, call, snapshot, item, window, limit):
    unit, method = item.options["unit"], item.options["method_version"]
    if not isinstance(raw, sdk.PreparedResult) and not (type(raw) is dict and "schema" in raw):
        checked_result(raw, unit, method, limit)
        return raw
    ledger = call.health.ledger
    invocation = ledger.invocation
    identity = MetricIdentity(
        invocation.owner,
        "1" * 64,
        item.registration.local_id,
        instant_us(window.start),
        instant_us(window.stop),
        window.timezone,
        snapshot.version,
        "dev_tree",
        "2" * 64,
        method,
        unit,
    )
    result = resolve_result(raw, ledger=ledger, invocation=invocation, identity=identity)
    checked_result(
        sdk.MetricResult(
            result.value,
            unit,
            method,
            result.evidence.ids,
            result.uncertainty,
            result.missing_reason,
        ),
        unit,
        method,
        limit,
    )
    return result
