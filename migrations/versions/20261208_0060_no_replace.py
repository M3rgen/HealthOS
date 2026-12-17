"""Refuse conflicting inserts into older append-only tables in the test engine.

Like 0056, reject conflicts on the primary and unique keys before REPLACE can
delete a row with recursive triggers off. Keep tables with conflict-tolerant
writers out of this list: a BEFORE INSERT exception would defeat DO NOTHING.
Both directions leave the archive rows intact, and PostgreSQL only advances
or rewinds the Alembic stamp.
"""

from alembic import op

revision = "20261208_0060_no_replace"
down_revision = "20261204_0059_selected_inputs"
branch_labels = None
depends_on = None

_ID = (("id",),)
_KEYS = {
    "apple_import_package_members": (*_ID, ("package_id", "position")),
    "apple_import_packages": (*_ID, ("import_id",)),
    "garmin_activity_results": _ID,
    "garmin_api_responses": _ID,
    "garmin_daily_projections": _ID,
    "garmin_day_times": _ID,
    "garmin_heart_members": (("set_id", "sample_key"),),
    "garmin_heart_sets": _ID,
    "garmin_record_observations": (*_ID, ("response_id", "raw_record_id")),
    "garmin_time_evidence": (("raw_record_id",),),
    "google_account_rebind_events": (*_ID, ("credential_version_id",)),
    "manual_measurement_flag_events": _ID,
    "manual_measurements": _ID,
    "manual_workouts": _ID,
    "oauth_credential_versions": _ID,
    "plan_versions": (*_ID, ("content_sha256",)),
    "raw_api_responses": _ID,
    "raw_health_data_events": _ID,
    "raw_health_data_versions": (*_ID, ("raw_id", "version")),
    "raw_rejection_acks": _ID,
    "raw_source_agreements": _ID,
    "raw_source_decisions": _ID,
    "raw_source_devices": _ID,
    "retrieval_event_rejections": (("event_id",),),
    "retrieval_events": _ID,
    "retrieval_receipts": _ID,
    "sleep_main_choice_events": _ID,
    "webhook_status_events": _ID,
}


def _trigger_sql(table: str, keys: tuple[tuple[str, ...], ...]) -> str:
    clauses = []
    for key in keys:
        match = " AND ".join(f"{column} = NEW.{column}" for column in key)
        clauses.append(f"EXISTS (SELECT 1 FROM {table} WHERE {match})")
    conflicts = "\n  OR ".join(clauses)
    return (
        f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}\n"
        f"WHEN {conflicts}\n"
        f"BEGIN SELECT RAISE(ABORT, '{table} keeps every record: conflicting insert refused'); END"
    )


SQLITE_TRIGGER_SQL = {
    f"{table}_no_replace": (table, _trigger_sql(table, keys)) for table, keys in _KEYS.items()
}


def upgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        for _, sql in SQLITE_TRIGGER_SQL.values():
            op.execute(sql)


def downgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        for name in SQLITE_TRIGGER_SQL:
            op.execute(f"DROP TRIGGER {name}")
