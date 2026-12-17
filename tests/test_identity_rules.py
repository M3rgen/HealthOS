"""Identity rule report and private HTTP route. The sessions fixture also runs on PostgreSQL."""

import ast
import json
import re
from datetime import timedelta
from pathlib import Path

import httpx
from identity_records import HEART, NEW_NAME, T0, heart, legacy
from sqlalchemy import event, func, select, text
from support.identity import archive_with_duplicates

from app import main
from app.core.config import Settings
from app.db.session import get_session
from app.models.identity_constants import DECISIONS, REASONS, REFUTED
from app.models.identity_tables import (
    IdentityDeferredDeletion,
    IdentityReconcileState,
    RawSourceChain,
    RawSourceChainEvent,
    RawSourceDecision,
    RawSourcePair,
)
from app.services.dashboard_views.identity_rules import OPEN_REASONS, RULES, identity_rule_report
from app.services.identities.identity_backfill import identity_backfill

ROOT = Path(__file__).resolve().parents[1]
ROUTE = "/api/identity/rules"
AUTH = {"Authorization": "Bearer synthetic-identity-rules-test-token"}


def counts(report):
    return {row["rule"]: row["count"] for row in report["rules"]}


async def test_rule_list_is_fixed_and_empty_archive_counts_nothing(sessions):
    async with sessions() as session:
        report = await identity_rule_report(session, now=T0)
    assert [row["rule"] for row in report["rules"]] == [rule.rule for rule in RULES]
    assert len(set(counts(report))) == 35
    assert all(
        row["count"] is None if row["scope"] == "last_run" else row["count"] == 0
        for row in report["rules"]
    )
    assert report["runs"] == 0
    assert report["last_run_at"] is None
    assert report["checked_at"] == T0.isoformat()


async def test_counts_follow_a_real_backfill(sessions):
    await archive_with_duplicates(sessions)
    await identity_backfill(sessions)

    async with sessions() as session:
        first = await identity_rule_report(session, now=T0)
        second = await identity_rule_report(session, now=T0 + timedelta(seconds=1))
        chains = await session.scalar(
            select(func.count()).where(RawSourceChain.decided_by.in_(("backfill", "reconciler")))
        )
        runs = await session.scalar(select(func.sum(IdentityReconcileState.runs)))

    expected = {"package-suffix-change": 1, "interval-shape-change": 1, "growing-interval": 2}
    assert {reason: counts(first)[reason] for reason in REASONS} == {
        reason: expected.get(reason, 0) for reason in REASONS
    }
    assert counts(first)["chain-linked"] == chains
    assert first["runs"] == runs and runs > 0
    assert all(type(row["count"]) is int for row in first["rules"] if row["scope"] == "last_run")
    assert first.pop("checked_at") != second.pop("checked_at")
    assert first == second


async def test_open_reason_of_a_source_seen_alongside_is_counted(sessions):
    hour = timedelta(hours=1)
    later = T0 + timedelta(minutes=1)
    await legacy(sessions, HEART, heart(60), T0, last=T0 + 3 * hour)
    await legacy(sessions, HEART, heart(61, at=later), T0, last=T0 + 3 * hour)
    await legacy(sessions, HEART, heart(60, name=NEW_NAME), T0 + 9 * hour, last=T0 + 30 * hour)
    await legacy(
        sessions, HEART, heart(61, at=later, name=NEW_NAME), T0 + 9 * hour, last=T0 + 30 * hour
    )
    await legacy(sessions, HEART, heart(90, name="Example Watch"), T0, last=T0 + 30 * hour)
    await identity_backfill(sessions)

    async with sessions() as session:
        payload = await session.scalar(
            select(IdentityReconcileState.last_result).where(
                IdentityReconcileState.data_type == HEART.name
            )
        )
        [entry] = json.loads(payload)["open"]["ambiguous"]
        report = await identity_rule_report(session)
    assert counts(report)[OPEN_REASONS[entry["why"]]] == 1
    assert counts(report)["open-other"] == 0


async def test_unlisted_and_unknown_reasons_go_to_other(sessions):
    why = next(iter(OPEN_REASONS))
    latest = T0 + timedelta(days=1)
    async with sessions.begin() as session:
        session.add(
            IdentityReconcileState(
                data_type="synthetic-broken",
                runs=1,
                last_finished_at=latest,
                last_result="not json",
            )
        )
    async with sessions() as session:
        missing = await identity_rule_report(session)
    assert all(row["count"] is None for row in missing["rules"] if row["scope"] == "last_run")
    assert missing["last_run_at"] == latest.isoformat()

    async with sessions.begin() as session:
        session.add_all(
            [
                IdentityReconcileState(
                    data_type="synthetic-capped",
                    runs=3,
                    last_finished_at=T0,
                    last_result=json.dumps(
                        {
                            "ambiguous": 23,
                            "open": {"ambiguous": [{"why": why}] * 20},
                            "kept_differing": 1,
                            "conflicts": False,
                            "review_distinct": 2,
                            "deletions_kept": "5",
                            "deletions_suspicious": -1,
                        }
                    ),
                ),
                IdentityReconcileState(
                    data_type="synthetic-new-reason",
                    runs=2,
                    last_finished_at=T0,
                    last_result=json.dumps(
                        {
                            "ambiguous": 1,
                            "open": {"ambiguous": [{"why": "unrecognized reason"}]},
                            "kept_differing": 2,
                            "conflicts": True,
                            "deletions_kept": 3.5,
                        }
                    ),
                ),
            ]
        )

    async with sessions() as session:
        report = await identity_rule_report(session)
    assert report["runs"] == 6
    assert report["last_run_at"] == latest.isoformat()
    result = counts(report)
    assert result[OPEN_REASONS[why]] == 20
    assert result["open-other"] == 4
    assert result["kept-differing"] == 3
    assert result["review-distinct"] == 2
    assert result["link-conflict"] == result["deletion-kept"] == result["deletion-suspicious"] == 0


async def test_no_label_fingerprint_or_value_leaves_the_report(sessions):
    name = "Synthetic Band Q7"
    fingerprint = "ab41de95f708c632" * 4
    prefix = fingerprint[:12]
    data_type = HEART.name
    value = 173
    first = await legacy(sessions, HEART, heart(value, name=name), T0)
    second = await legacy(sessions, HEART, heart(value, at=T0 + timedelta(minutes=1)), T0)
    async with sessions.begin() as session:
        for i, decider in enumerate(("backfill", "reconciler", "owner"), start=1):
            evidence = {"name": name, "fingerprint": fingerprint, "value": value}
            if decider != "backfill":
                evidence["premise"] = prefix
            session.add(
                RawSourceChain(
                    id=i,
                    data_type=data_type,
                    from_fingerprint=fingerprint,
                    to_fingerprint=str(i) * 64,
                    from_label=name,
                    to_label=prefix,
                    decided_by=decider,
                    evidence=json.dumps(evidence),
                    decided_at=T0,
                )
            )
        session.add(
            RawSourceChainEvent(
                data_type=data_type,
                from_fingerprint=fingerprint,
                to_fingerprint="1" * 64,
                event=REFUTED,
                evidence=json.dumps(evidence),
                occurred_at=T0,
            )
        )
        session.add(
            RawSourceDecision(
                id=1,
                data_type=data_type,
                first_fingerprint=fingerprint,
                second_fingerprint="3" * 64,
                first_label=name,
                second_label=prefix,
                decision="link",
                note=f"{name} {prefix} {fingerprint}",
                decided_at=T0,
            )
        )
        session.add(
            RawSourcePair(
                data_type=data_type,
                first_fingerprint="1" * 64,
                second_fingerprint=fingerprint,
                identity_key="synthetic-key",
                seen_together_at=T0,
            )
        )
        session.add_all(
            IdentityDeferredDeletion(
                raw_id=raw_id,
                data_type=data_type,
                fingerprint=fingerprint,
                returned_by="1" * 64,
                first_deferred_at=T0,
                last_deferred_at=T0,
                resolved_at=resolved,
            )
            for raw_id, resolved in ((first, None), (second, T0))
        )
        session.add(
            IdentityReconcileState(
                data_type=data_type,
                runs=1,
                last_result=json.dumps(
                    {
                        "ambiguous": 1,
                        "open": {
                            "ambiguous": [
                                {
                                    "source": name,
                                    "fingerprint": fingerprint,
                                    "why": f"Unknown reason from {name}",
                                    "candidates": [{"source": prefix, "value": value}],
                                }
                            ]
                        },
                    }
                ),
            )
        )
    async with sessions() as session:
        report = await identity_rule_report(session, now=T0)
    serialized = json.dumps(report)
    assert all(
        private not in serialized for private in (name, fingerprint, prefix, data_type, str(value))
    )
    assert {rule: count for rule, count in counts(report).items() if count} == {
        "chain-linked": 2,
        "chain-linked-on-premise": 1,
        "chain-refuted": 1,
        "open-other": 1,
        "decision-link": 1,
        "evidence-keys": 1,
        "deletion-deferred": 2,
        "deletion-deferred-open": 1,
    }


async def test_report_runs_seven_selects_and_never_reads_the_raw_table(sessions):
    statements = []
    engine = sessions.kw["bind"].sync_engine

    def trace(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    async with sessions() as session:
        await session.execute(text("SELECT 1"))
        event.listen(engine, "before_cursor_execute", trace)
        try:
            await identity_rule_report(session)
        finally:
            event.remove(engine, "before_cursor_execute", trace)

    assert len(statements) == 7
    assert all(sql.startswith("SELECT ") and "FOR UPDATE" not in sql.upper() for sql in statements)
    assert all(not re.search(r"\braw_health_data\b(?!_)", sql) for sql in statements)
    assert [re.search(r"\bFROM (\w+)", sql)[1] for sql in statements] == [
        "raw_source_chains",
        "raw_source_chain_events",
        "raw_health_data_supersessions",
        "raw_source_pairs",
        "raw_source_decisions",
        "identity_deferred_deletions",
        "identity_reconcile_state",
    ]


def test_open_reasons_match_the_chain_rule_code():
    path = ROOT / "app/services/identities/source_chain_rules.py"
    recorded = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        if not (
            getattr(node.func, "attr", None) == "note" or getattr(node.func, "id", None) == "note"
        ):
            continue
        why = node.args[1]
        if isinstance(why, ast.Constant) and isinstance(why.value, str):
            recorded.add(why.value)
    assert recorded == set(OPEN_REASONS)
    assert {
        rule.rule for rule in RULES if rule.group == "link" and rule.scope == "all_time"
    } == set(REASONS)
    assert {rule.rule for rule in RULES if rule.group == "owner"} == {
        f"decision-{decision}" for decision in DECISIONS
    }


def test_every_rule_has_interface_labels():
    source = (ROOT / "frontend/src/i18n/identity-rules.js").read_text()
    for rule in RULES:
        for key in (rule.group, rule.rule, rule.scope):
            assert source.count(f"'{key}'") + source.count(f'"{key}"') >= 2, key


async def test_identity_rules_http_is_authenticated_and_no_store(sessions, monkeypatch):
    settings = Settings(_env_file=None, app_env="test", app_ui_token=AUTH["Authorization"][7:])
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()

    async def session():
        async with sessions() as connection:
            yield connection

    app.dependency_overrides[get_session] = session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost", headers=AUTH
    ) as client:
        denied = await client.get(ROUTE, headers={"Authorization": "Bearer wrong"})
        assert denied.status_code == 401
        response = await client.get(ROUTE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"checked_at", "runs", "last_run_at", "rules"}
