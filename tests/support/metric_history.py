"""Invented metric results for the history store, migration and backup suites."""

import json
from dataclasses import asdict
from hashlib import sha256

from app.services.operations.metric_history_store import HistoryOwner, PreparedHistory

PLUGIN = "fixture.counter"
METRIC = "toy_counter"
OWNER = HistoryOwner(PLUGIN, sha256(b"fixture metric owner").hexdigest())


def digest(label: str) -> str:
    return sha256(label.encode()).hexdigest()


def prepared(
    revision: int = 1,
    *,
    window: int = 1,
    metric: str = METRIC,
    owner: HistoryOwner = OWNER,
    value: int | float | None = 4.125,
) -> PreparedHistory:
    sample = "projection.fixture.toy_counter.synthetic." + digest(f"sample {revision}")
    return PreparedHistory(
        plugin_id=owner.plugin_id,
        local_id=metric,
        owner_key=owner.owner_key,
        owner_kind="installed",
        format_version=1,
        read_contract=1,
        plugin_version="0.0.1",
        release_kind="archive",
        release_digest=digest("fixture release"),
        method_version="fixture-counter/1",
        unit="ticks",
        parameters={"include_fixture": True},
        window_start_us=window * 100,
        window_stop_us=window * 100 + 99,
        timezone="UTC",
        window_key=digest(f"window {window}"),
        provenance="host_read",
        cutoff_basis="read_snapshot",
        cutoff_us=window * 100 + 100,
        inputs={
            "state": "host_read",
            "members": [{"key": sample}],
            "count": 1,
            "digest": digest(f"manifest {revision}"),
            "complete": True,
        },
        evidence={"ids": [sample], "count": 1, "digest": digest(sample), "complete": True},
        coverage={"kind": "selected_value_presence", "requested_days": 1, "closed_days": 1},
        selection=[{"fixture": "Çekirdek", "cutoff_us": window * 100 + 100}],
        input_digest=digest(f"input {revision}"),
        result_digest=digest(f"result {revision} {value}"),
        value=value,
        missing_reason="unavailable" if value is None else None,
        uncertainty=None,
    )


def row_values(revision: int = 1, **overrides):
    item = prepared(revision)
    values = asdict(item)
    for key in ("parameters", "inputs", "coverage", "selection", "evidence"):
        values[key] = json.dumps(values[key], ensure_ascii=False)
    return (
        values | {"entry_bytes": 2048, "result_version": revision, "produced_us": 1234} | overrides
    )
