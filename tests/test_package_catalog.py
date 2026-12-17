import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from garmin_records import daily_steps
from garmin_records import store_page as store_garmin_page
from sqlalchemy import Column, Integer, Table, create_engine, insert, inspect, select
from support.migration_chain import HEAD
from support.package_columns import PINNED_COLUMNS

from app.core.config import get_settings
from app.core.providers import GARMIN, GOOGLE
from app.core.timeutil import as_utc
from app.db.base import Base
from app.models.health import Steps
from app.models.sleep_choices import ACTIONS
from app.services.archive.package import catalog
from app.services.archive.package.catalog import TableClass
from app.services.operations.plugin_operator_reads import standalone_import
from app.services.providers.garmin_normalize import build_rows, normalize_window
from app.services.synchronization.reconciliation_reports import list_runs

STAMP = datetime(2026, 1, 2, tzinfo=UTC)


def test_model_and_migrated_tables_have_one_class(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'package_catalog.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    engine = create_engine(database_url)
    try:
        config = Config("alembic.ini")
        assert ScriptDirectory.from_config(config).get_heads() == [HEAD]
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_heads() == (HEAD,)
            schema = inspect(connection)
            catalog.validate_inventory(schema.get_table_names())
            for name, columns in PINNED_COLUMNS.items():
                assert {column["name"] for column in schema.get_columns(name)} == set(
                    columns.split()
                ), name
            assert "raw_health_data_history" in schema.get_view_names()
            assert set(schema.get_view_names()).isdisjoint(catalog.TABLE_CATALOG)
            assert [column["name"] for column in schema.get_columns("alembic_version")] == [
                "version_num"
            ]
        assert {spec.category for spec in catalog.TABLE_CATALOG.values()} == set(TableClass)
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_duplicate_registration_is_rejected():
    spec = catalog.TABLE_CATALOG["raw_health_data"]
    with pytest.raises(ValueError, match="Duplicate table classification.*raw_health_data"):
        catalog._index_specs([spec, replace(spec, category=TableClass.PROVENANCE)])


def test_unclassified_table_names_the_missing_table():
    name = "plugin_unclassified_test_table"
    with pytest.raises(ValueError, match=f"Database .*unclassified.*{name}"):
        catalog.validate_inventory([*catalog.TABLE_CATALOG, name])


def test_stale_classification_is_rejected():
    with pytest.raises(ValueError, match="missing from inventory.*apple_payloads"):
        catalog.validate_inventory(catalog.TABLE_CATALOG.keys() - {"apple_payloads"})


def test_unclassified_model_names_the_missing_table():
    name = "plugin_unclassified_test_model"
    assert name not in catalog.TABLE_CATALOG
    assert name not in Base.metadata.tables
    planted = Table(name, Base.metadata, Column("id", Integer, primary_key=True))
    try:
        with pytest.raises(ValueError, match=f"ORM .*unclassified.*{name}"):
            catalog.validate_inventory(catalog.TABLE_CATALOG)
    finally:
        Base.metadata.remove(planted)


def test_owner_choices_and_apple_members_are_included():
    for name in (
        "sleep_main_choice_events",
        "manual_measurement_flag_events",
        "plan_versions",
        "plan_state",
    ):
        assert catalog.TABLE_CATALOG[name].category == TableClass.OWNER_INPUT
        assert catalog.row_columns(name) == tuple(Base.metadata.tables[name].columns.keys())
    sleep = Base.metadata.tables["sleep_main_choice_events"]
    assert ACTIONS == ("main", "auto")
    assert {"action", "provider", "source", "method", "start_time", "end_time"} <= set(
        catalog.row_columns(sleep.name)
    )
    assert sleep.c.start_time.type.timezone and sleep.c.end_time.type.timezone

    package_columns = {
        "id",
        "import_id",
        "sha256",
        "member_list",
        "skipped_members",
        "skipped_elements",
        "byte_size",
        "member_count",
        "members_listed",
    }
    member_columns = {
        "id",
        "package_id",
        "position",
        "name",
        "kind",
        "compressed_size",
        "uncompressed_size",
    }
    for name, required in (
        ("apple_imports", {"id"}),
        ("apple_import_packages", package_columns),
        ("apple_import_package_members", member_columns),
    ):
        assert catalog.TABLE_CATALOG[name].category == TableClass.PROVENANCE
        assert required <= set(catalog.row_columns(name))
        assert catalog.row_columns(name) == tuple(Base.metadata.tables[name].columns.keys())
    assert {
        fk.target_fullname for fk in Base.metadata.tables["apple_import_packages"].foreign_keys
    } == {"apple_imports.id"}
    members = Base.metadata.tables["apple_import_package_members"]
    assert {fk.target_fullname for fk in members.foreign_keys} == {"apple_import_packages.id"}


def test_credentials_have_no_row_selector():
    secrets = {"oauth_tokens", "oauth_credential_versions", "google_account_rebind_events"}
    assert {
        s.name for s in catalog.TABLE_CATALOG.values() if s.category == TableClass.SECRET
    } == secrets
    for name in secrets:
        spec = catalog.TABLE_CATALOG[name]
        assert spec.column_policy == catalog.NO_ROWS
        assert catalog.row_columns(name) == ()

    version = catalog.TABLE_CATALOG["alembic_version"]
    assert version.category == TableClass.OPERATIONAL
    assert version.column_policy == "version_num → application.alembic_heads[]"
    assert catalog.row_columns(version.name) == ()


def test_secret_category_enforces_exclusion_independently_of_policy(monkeypatch):
    spec = catalog.TABLE_CATALOG["oauth_tokens"]
    with pytest.raises(ValueError, match="Secret tables cannot export rows"):
        replace(spec, column_policy=catalog.ALL_COLUMNS)

    # Even corrupt in-memory metadata must not open a credential selection.
    corrupt = replace(spec)
    object.__setattr__(corrupt, "column_policy", catalog.ALL_COLUMNS)
    monkeypatch.setattr(catalog, "TABLE_CATALOG", catalog.TABLE_CATALOG | {spec.name: corrupt})
    assert catalog.row_columns(spec.name) == ()
    for include_derived in (True, False):
        assert catalog.select_rows(spec.name, include_derived=include_derived) is None


def test_retained_column_sets_are_pinned():
    assert {name for name in catalog.TABLE_CATALOG if catalog.row_columns(name)} == set(
        PINNED_COLUMNS
    )
    for name, columns in PINNED_COLUMNS.items():
        expected = set(columns.split())
        assert set(Base.metadata.tables[name].columns.keys()) == expected, name
        if name == "plugin_webhook_deliveries":
            expected.remove("delivery_id")
        assert set(catalog.row_columns(name)) == expected, name


@pytest.mark.parametrize(
    ("name", "category", "fields"),
    [
        (
            "manual_workouts",
            TableClass.OWNER_INPUT,
            "exercise_type start_time end_time calories_kcal distance_meters",
        ),
        ("manual_measurements", TableClass.OWNER_INPUT, "metric measured_at value"),
        (
            "context_journal_entries",
            TableClass.OWNER_INPUT,
            "id kind answer event_at window_start window_end score label_id event_precision "
            "timezone utc_offset_minutes supersedes_id entered_at",
        ),
        ("context_journal_labels", TableClass.OWNER_INPUT, "id kind name name_key created_at"),
        (
            "plugin_observations",
            TableClass.RAW,
            "legacy_record_id legacy_payload_id legacy_import_id event details source_deleted_at",
        ),
        (
            "plugin_legacy_archives",
            TableClass.RAW,
            "evidence_type legacy_table legacy_pk "
            "canonical_record_id verified_count verified_sha256",
        ),
        (
            "retrieval_receipts",
            TableClass.PROVENANCE,
            "id started_at parent_event_id queried_from queried_to resume_token_hash",
        ),
        (
            "retrieval_events",
            TableClass.PROVENANCE,
            "receipt_id kind occurred_at next_token_hash returned_count error_type",
        ),
        (
            "plugin_import_operations",
            TableClass.PROVENANCE,
            "id status progress bytes_read records_read started_at finished_at error_code",
        ),
        (
            "raw_health_data_pending_misses",
            TableClass.PROVENANCE,
            "raw_id data_type first_missed_at",
        ),
        (
            "reconciliation_runs",
            TableClass.PROVENANCE,
            "id status requested_from requested_to started_at finished_at error_type",
        ),
        (
            "reconciliation_results",
            TableClass.PROVENANCE,
            "run_id data_type status pages_committed "
            "inserted updated unchanged source_deleted error_type",
        ),
        (
            "plugin_metric_results",
            TableClass.PLUGIN_RESULT,
            "owner_key local_id result_version method_version inputs evidence value missing_reason",
        ),
    ],
)
def test_named_history_and_owner_input_are_unfiltered(name, category, fields):
    statement = catalog.select_rows(name, include_derived=False)
    assert statement is not None
    assert set(fields.split()) <= set(statement.selected_columns.keys())
    assert statement.whereclause is None
    assert statement.get_final_froms() == [Base.metadata.tables[name]]
    assert catalog.row_class(name, include_derived=False) == category


@pytest.mark.parametrize(
    "name",
    [
        "fetch_rounds",
        "backfill_jobs",
        "sync_state",
        "reliability_state",
        "retrieval_checkpoints",
        "plugin_event_deliveries",
        "plugin_restart_sessions",
        "plugin_send_grants",
        "plugin_read_source_grants",
    ],
)
def test_named_operational_state_is_excluded(name):
    assert catalog.TABLE_CATALOG[name].category == TableClass.OPERATIONAL
    for include_derived in (True, False):
        assert catalog.select_rows(name, include_derived=include_derived) is None


async def test_garmin_token_rows_have_metadata_only(sessions):
    table = Base.metadata.tables["garmin_api_responses"]
    marker = "synthetic-historical-exchange"
    health = b'{"totalSteps":42}'
    async with sessions() as session:
        for kind, body, header in (
            ("token", marker.encode(), {"authorization": marker}),
            ("steps", health, {"content-type": "application/json"}),
        ):
            await session.execute(
                insert(table).values(
                    kind=kind,
                    fetched_at=STAMP,
                    method="POST",
                    path="/synthetic",
                    query=marker if kind == "token" else None,
                    request_sha256="0" * 64,
                    status_code=200,
                    headers=header,
                    body=body,
                    body_size=len(body),
                    body_sha256=hashlib.sha256(body).hexdigest(),
                )
            )
        statement = catalog.select_rows(table.name, include_derived=False)
        assert statement is not None
        token, data = (await session.execute(statement.order_by(table.c.id))).mappings()
        assert {k for k, v in token.items() if v is not None} == {
            "id",
            "fetched_at",
            "status_code",
            "body_size",
            "body_sha256",
        }
        assert token["body_size"] == len(marker)
        assert token["body_sha256"] == hashlib.sha256(marker.encode()).hexdigest()
        assert data["body"] == health
        assert data["headers"] == {"content-type": "application/json"}
        assert await session.scalar(select(table.c.body).where(table.c.kind == "token")) == (
            marker.encode()
        )


@pytest.mark.parametrize(
    ("table_name", "kind", "raw_kind", "measurements"),
    [
        ("steps", "steps", "steps", {"count": Decimal("42")}),
        ("sleep_sessions", "sleep", "sleep-summaries", {"duration_seconds": Decimal("3600")}),
    ],
)
async def test_garmin_replay_links_alone_cannot_reproduce_device_labels(
    sessions, table_name, kind, raw_kind, measurements
):
    table = Base.metadata.tables[table_name]
    raw = Base.metadata.tables["garmin_raw_records"]
    projection = Base.metadata.tables["garmin_daily_projections"]
    provenance = {
        "device": "synthetic-device",
        "source_timezone": "UTC",
        "created_at": STAMP,
        "updated_at": STAMP,
    }
    ids = [uuid4() for _ in range(6)]
    async with sessions() as session:
        for offset, identifier in enumerate(ids):
            start = STAMP + timedelta(days=offset)
            end = start + (timedelta(days=1) if kind == "steps" else timedelta(hours=1))
            body = (
                {"totalSteps": 42}
                if kind == "steps"
                else {
                    "sleepStartTimestampGMT": int(start.timestamp() * 1000),
                    "sleepEndTimestampGMT": int(end.timestamp() * 1000),
                    "sleepTimeSeconds": 3600,
                }
            )
            source = f"{kind}:{start.date()}"
            key = f"garmin:{source}:v2"
            await session.execute(
                insert(table).values(
                    id=identifier,
                    provider=GOOGLE if offset == 4 else GARMIN,
                    source_record_id=source,
                    google_data_point_id=key,
                    start_time=start,
                    end_time=end,
                    quarantine_reason="synthetic annotation" if offset == 5 else None,
                    **provenance,
                    **measurements,
                )
            )
            if offset == 0:  # Sole copy.
                continue
            raw_id = await session.scalar(
                insert(raw)
                .values(
                    kind=raw_kind,
                    key=str(start.date()),
                    body=body,
                    body_sha256=hashlib.sha256(repr(body).encode()).hexdigest(),
                    first_seen_at=STAMP,
                )
                .returning(raw.c.id)
            )
            if offset == 2:  # A bare key match does not prove conversion.
                continue
            # An earlier complete link cannot repair a dangling most-recent claim.
            for input_id in (raw_id, 0) if offset == 3 else (raw_id,):
                await session.execute(
                    insert(projection).values(
                        source_record_id=source,
                        normalized_key=key,
                        raw_record_ids={raw_kind: input_id},
                    )
                )
        default = catalog.select_rows(table_name, include_derived=True)
        required = catalog.select_rows(table_name, include_derived=False)
        assert default is not None and required is not None
        all_rows = {row["id"]: row for row in (await session.execute(default)).mappings()}
        kept = {}
        for row in (await session.execute(required)).mappings():
            projected = catalog.project_row(table_name, row, include_derived=False)
            assert projected is not None
            kept[row["id"]] = projected
        assert all_rows.keys() == set(ids)
        assert kept == all_rows
        assert set(kept[ids[0]]) == set(PINNED_COLUMNS[table_name].split())
        assert {field: kept[ids[0]][field] for field in measurements} == measurements


async def test_garmin_device_rename_preserves_both_days(sessions):
    day_a, day_b = STAMP.date(), (STAMP + timedelta(days=1)).date()
    labels = {day_a: "Synthetic watch A", day_b: "Synthetic watch B"}
    for day, label in labels.items():
        await store_garmin_page(sessions, "steps", [daily_steps(day, steps=42)], STAMP)
        async with sessions.begin() as session:
            await normalize_window(session, day, day, device=label)

    raw_table = Base.metadata.tables["garmin_raw_records"]
    async with sessions() as session:
        raw = dict((await session.execute(select(raw_table.c.key, raw_table.c.body))).all())
        assert all(label not in str(raw) for label in labels.values())
        latest, _ = build_rows({"steps": raw}, day_a, day_b, labels[day_b])
        assert [row["device"] for row in latest[Steps]] == [labels[day_b], labels[day_b]]
        for include_derived in (True, False):
            query = catalog.select_rows("steps", include_derived=include_derived)
            assert query is not None
            selected = {
                row["source_record_id"]: catalog.project_row(
                    "steps", row, include_derived=include_derived
                )
                for row in (await session.execute(query)).mappings()
            }
            assert set(selected) == {f"steps:{day_a}", f"steps:{day_b}"}
            for replay, (day, label) in zip(latest[Steps], labels.items(), strict=True):
                archived = selected[f"steps:{day}"]
                assert archived is not None
                stable = {
                    key: as_utc(value) if isinstance(value, datetime) else value
                    for key, value in archived.items()
                    if key not in {"id", "created_at", "updated_at"}
                }
                assert stable == replay | {
                    "device": label,
                    "is_quarantined": False,
                    "quarantine_reason": None,
                }


async def test_failed_webhook_links_payload_and_import_without_replay_state(sessions):
    tables = Base.metadata.tables
    delivery = tables["plugin_webhook_deliveries"]
    operation = tables["plugin_import_operations"]
    owner, handler = "synthetic-plugin", "receiver"
    payload_id, failed_id, pending_id = (str(uuid4()) for _ in range(3))
    data = b"synthetic unreadable payload"
    async with sessions() as session:
        await session.execute(
            insert(tables["installed_plugins"]).values(
                id=owner,
                registry_identity="synthetic",
                state="disabled",
            )
        )
        await session.execute(
            insert(tables["plugin_payloads"]).values(
                id=payload_id,
                plugin_id=owner,
                channel=handler,
                source="synthetic",
                media_type="application/octet-stream",
                headers={},
                body=data,
                body_size=len(data),
                body_sha256=hashlib.sha256(data).hexdigest(),
                complete=True,
            )
        )
        for operation_id, status in ((failed_id, "failed"), (pending_id, "incomplete")):
            await session.execute(
                insert(operation).values(
                    id=operation_id,
                    plugin_id=owner,
                    channel=handler,
                    status=status,
                )
            )
        for key, operation_id, status in (
            ("id:synthetic-failure", failed_id, "failed"),
            ("nonce:synthetic-marker", failed_id, "nonce"),
            ("id:synthetic-pending", pending_id, "pending"),
        ):
            await session.execute(
                insert(delivery).values(
                    plugin_id=owner,
                    source=handler,
                    delivery_id=key,
                    payload_id=payload_id,
                    import_id=operation_id,
                    status=status,
                    received_at=STAMP,
                    error_code="invalid_delivery" if status == "failed" else None,
                )
            )
        statement = catalog.select_rows(delivery.name, include_derived=False)
        assert statement is not None
        history = (await session.execute(statement)).mappings().all()
        assert len(history) == 2
        assert {row["import_id"]: row["status"] for row in history} == {
            failed_id: "failed",
            pending_id: "incomplete",
        }
        failed = next(row for row in history if row["import_id"] == failed_id)
        assert set(failed) == {
            "plugin_id",
            "source",
            "payload_id",
            "import_id",
            "status",
            "error_code",
            "received_at",
        }
        assert (failed["source"], failed["payload_id"], failed["error_code"]) == (
            handler,
            payload_id,
            "invalid_delivery",
        )
        assert not (await session.scalars(select(operation.c.id).where(standalone_import()))).all()


async def test_partial_interrupted_and_failed_reconciliation_remains_readable(sessions):
    runs = Base.metadata.tables["reconciliation_runs"]
    results = Base.metadata.tables["reconciliation_results"]
    async with sessions() as session:
        for index, status in enumerate(("partial", "running", "failed")):
            started = STAMP + timedelta(days=index)
            identifier = uuid4()
            finished = None if status == "running" else started + timedelta(minutes=1)
            await session.execute(
                insert(runs).values(
                    id=identifier,
                    status=status,
                    requested_from=STAMP - timedelta(days=1),
                    requested_to=STAMP,
                    started_at=started,
                    finished_at=finished,
                )
            )
            await session.execute(
                insert(results).values(
                    run_id=identifier,
                    data_type="steps",
                    status=status,
                    started_at=started,
                    finished_at=finished,
                    pages_committed=1 if status == "partial" else 0,
                    inserted=1 if status == "partial" else 0,
                )
            )
        report = await list_runs(session)
        run_query = catalog.select_rows(runs.name, include_derived=False)
        result_query = catalog.select_rows(results.name, include_derived=False)
        assert run_query is not None and result_query is not None
        archived_runs = {r["id"]: r for r in (await session.execute(run_query)).mappings()}
        archived_results = {
            r["run_id"]: r for r in (await session.execute(result_query)).mappings()
        }
        assert {r["status"] for r in archived_runs.values()} == {"partial", "running", "failed"}
        assert len(archived_runs) == len(archived_results) == report["total"] == 3
        for run in report["runs"]:
            assert archived_runs[run["id"]]["status"] == run["status"]
            result = archived_results[run["id"]]
            item = run["types"][0]
            assert (result["status"], result["pages_committed"], result["inserted"]) == (
                item["status"],
                item["pages_committed"],
                item["inserted"],
            )
