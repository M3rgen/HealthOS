"""Reviewed physical columns of every retained archive table, including masked fields."""

PINNED_COLUMNS = {
    "active_zone_minutes": (
        "start_time end_time minutes heart_rate_zone id google_data_point_id provider "
        "source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "apple_import_package_members": (
        "id package_id position name kind compressed_size uncompressed_size"
    ),
    "apple_import_packages": (
        "id import_id sha256 byte_size format member_list member_count members_listed "
        "skipped_members skipped_elements recorded_at"
    ),
    "apple_imports": (
        "id channel origin status filename started_at finished_at bytes_read records_read "
        "records_new rows_written export_date error summary updated_at"
    ),
    "apple_payloads": "id received_at channel headers body body_sha256 body_size",
    "apple_raw_records": (
        "id channel kind type key body body_sha256 source_name device start_time end_time "
        "payload_id import_id first_seen_at"
    ),
    "apple_sources": (
        "source_name device first_seen_at last_seen_at last_data_at data_types channels records"
    ),
    "archive_redactions": "id redacted_at table_name row_id revision body_sha256 body_size reason",
    "context_journal_entries": (
        "id kind answer event_at window_start window_end score label_id event_precision "
        "timezone utc_offset_minutes supersedes_id entered_at"
    ),
    "context_journal_labels": "id kind name name_key created_at",
    "coverage_hours": (
        "data_type bucket source_digest first_counted counted quarantined source_deleted superseded"
    ),
    "coverage_sources": "digest source",
    "derived_days": (
        "day timezone method window_start window_stop civil_start civil_stop revision "
        "built_revision build_count result computed_at"
    ),
    "distance": (
        "start_time end_time meters id google_data_point_id provider source_record_id "
        "device source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "energy_expenditure": (
        "start_time end_time kcal id google_data_point_id provider source_record_id device "
        "source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "exercise_sessions": (
        "start_time end_time exercise_type duration_seconds calories_kcal distance_meters "
        "id google_data_point_id provider source_record_id device source_timezone "
        "is_quarantined quarantine_reason created_at updated_at"
    ),
    "garmin_activity_file_results": (
        "id activity_id activity_sha256 raw_record_id file_id status reason content_sha256 "
        "content_size fetched_at"
    ),
    "garmin_activity_files": (
        "id activity_id activity_sha256 raw_record_id body sha256 size fetched_at"
    ),
    "garmin_activity_results": "id source_record_id raw_record_id normalized_key",
    "garmin_api_responses": (
        "id fetched_at kind context_id method path query request_sha256 attempt status_code "
        "headers body body_sha256 body_size complete error"
    ),
    "garmin_daily_projections": "id source_record_id raw_record_ids normalized_key",
    "garmin_day_times": "id day day_ordinal raw_record_id",
    "garmin_heart_members": "set_id sample_key",
    "garmin_heart_sets": "id source_record_id raw_record_id members_sha256",
    "garmin_raw_records": "id kind key body body_sha256 response_id first_seen_at",
    "garmin_record_observations": "id raw_record_id response_id observed_at",
    "garmin_time_evidence": "raw_record_id day_ordinal offset_minutes",
    "garmin_track_sessions": "source_record_id source_sha256",
    "garmin_tracks": (
        "source_sha256 method_version status samples laps events summary sample_count"
    ),
    "google_heart_hours": "bucket revision built_revision method samples digest",
    "google_step_hours": "bucket revision built_revision method samples digest",
    "heart_rate": (
        "timestamp bpm motion_context id google_data_point_id provider source_record_id "
        "device source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "heart_rate_variability": (
        "timestamp rmssd metrics id google_data_point_id provider source_record_id device "
        "source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "identity_deferred_deletions": (
        "raw_id data_type fingerprint returned_by first_deferred_at last_deferred_at resolved_at"
    ),
    "identity_reconcile_state": (
        "data_type checkpoint_at full_run_at last_started_at last_finished_at last_mode "
        "last_result last_error pair_agreement pending_settle runs updated_at"
    ),
    "manual_measurement_flag_events": "id measurement_id flag action reason created_at",
    "manual_measurements": "id metric value measured_at created_at updated_at",
    "manual_workouts": (
        "id exercise_type start_time end_time calories_kcal distance_meters created_at updated_at"
    ),
    "oxygen_saturation": (
        "timestamp spo2 id google_data_point_id provider source_record_id device "
        "source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "package_imports": (
        "id imported_at manifest_sha256 format_version source_app_version source_alembic_heads "
        "table_counts result"
    ),
    "plan_state": "id schema_version start_date checked_item_ids created_at updated_at",
    "plan_versions": "id content content_sha256 imported_at schema_version",
    "plugin_import_operations": (
        "id plugin_id channel admission_key status lease_owner lease_expires_at "
        "heartbeat_at bytes_read records_read progress error_code started_at finished_at"
    ),
    "plugin_legacy_archives": (
        "id plugin_id evidence_type legacy_table legacy_pk channel kind source_key "
        "content_hash canonical_record_id verified_count verified_sha256 created_at"
    ),
    "plugin_metric_results": (
        "id plugin_id local_id owner_key owner_kind result_version format_version "
        "read_contract plugin_version release_kind release_digest method_version unit "
        "parameters window_start_us window_stop_us timezone window_key provenance "
        "cutoff_basis cutoff_us produced_us inputs evidence coverage selection input_digest "
        "result_digest value missing_reason uncertainty entry_bytes"
    ),
    "plugin_observations": (
        "id plugin_id record_id payload_id import_id legacy_record_id legacy_payload_id "
        "legacy_import_id legacy_record_type legacy_payload_type legacy_import_type event "
        "reason_code details source_deleted_at created_at"
    ),
    "plugin_payload_chunks": (
        "stream_id ordinal plugin_id channel body sha256 size_bytes received_at"
    ),
    "plugin_payloads": (
        "id plugin_id channel source media_type headers body body_sha256 body_size complete "
        "stream_id error_code received_at"
    ),
    "plugin_projection_outputs": (
        "kind normalized_key row_id plugin_id provider source_code output_key channel "
        "raw_kind source_key record_id source_record_id extra_fields"
    ),
    "plugin_records": (
        "id plugin_id channel kind source_key content_hash body source_name device "
        "source_start_time source_end_time source_timezone payload_id import_id "
        "legacy_payload_id legacy_import_id legacy_payload_type legacy_import_type "
        "received_at"
    ),
    "plugin_webhook_deliveries": (
        "plugin_id source delivery_id payload_id import_id status error_code received_at"
    ),
    "raw_api_responses": (
        "id fetched_at source context_id data_type method path query request_body attempt "
        "status_code headers body body_sha256 body_size complete error created_at"
    ),
    "raw_health_data": (
        "id google_data_point_id data_type source_start_time source_end_time "
        "source_timezone raw_json payload_hash first_seen_at last_seen_at source_deleted_at "
        "is_quarantined quarantine_reason payload_received_at payload_source response_id "
        "created_at updated_at"
    ),
    "raw_health_data_events": (
        "id raw_id data_type google_data_point_id event occurred_at previous_deleted_at created_at"
    ),
    "raw_health_data_identity": ("data_type identity_key raw_id google_data_point_id created_at"),
    "raw_health_data_pending_misses": "raw_id data_type first_missed_at",
    "raw_health_data_rejections": (
        "id data_type source context_id response_id ordinal reason element_sha256 "
        "element_json created_at"
    ),
    "raw_health_data_seen": "raw_id last_seen_at",
    "raw_health_data_supersessions": (
        "old_raw_id new_raw_id data_type old_google_data_point_id new_google_data_point_id "
        "reason old_fingerprint new_fingerprint same_reading new_payload_hash created_at"
    ),
    "raw_health_data_versions": (
        "id raw_id data_type google_data_point_id version raw_json payload_hash "
        "source_start_time source_end_time source_timezone received_at last_seen_at "
        "superseded_at source created_at response_id"
    ),
    "raw_rejection_acks": "id through_id created_at",
    "raw_source_agreements": (
        "id data_type first_fingerprint second_fingerprint identity_key same_reading "
        "counted_at created_at"
    ),
    "raw_source_chain_events": (
        "data_type from_fingerprint to_fingerprint event evidence occurred_at created_at"
    ),
    "raw_source_chains": (
        "id data_type from_fingerprint to_fingerprint from_label to_label decided_by "
        "evidence decided_at created_at"
    ),
    "raw_source_decisions": (
        "id data_type decision first_fingerprint second_fingerprint first_label "
        "second_label note decided_at created_at"
    ),
    "raw_source_devices": "id data_type fingerprint device decided_at created_at",
    "raw_source_pairs": (
        "data_type first_fingerprint second_fingerprint identity_key seen_together_at created_at"
    ),
    "raw_source_sightings": (
        "data_type fingerprint stable_class label data_source first_seen_at last_seen_at "
        "newest_record_at complete updated_at"
    ),
    "reconciliation_results": (
        "run_id data_type started_at finished_at status inserted updated unchanged "
        "source_deleted pages_committed error_type"
    ),
    "reconciliation_runs": (
        "id requested_from requested_to started_at finished_at status error_type"
    ),
    "respiratory_rate": (
        "timestamp metric_type breaths_per_minute id google_data_point_id provider "
        "source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "resting_heart_rate": (
        "timestamp bpm calculation_method id google_data_point_id provider source_record_id "
        "device source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "retrieval_event_rejections": "event_id rejected_count",
    "retrieval_events": (
        "id receipt_id kind occurred_at request_token_hash next_token_hash last_page "
        "returned_count returned_times first_record_at last_record_at unplaced_count "
        "error_type"
    ),
    "retrieval_receipts": (
        "id data_type lane owner requested_from requested_to queried_from queried_to "
        "query_filter basis access_method started_at starts_first resume_token_hash "
        "parent_event_id"
    ),
    "scalar_metrics": (
        "google_data_point_id data_type start_time end_time value unit attributes id "
        "provider source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "sleep_main_choice_events": ("id provider source method start_time end_time action created_at"),
    "sleep_sessions": (
        "start_time end_time duration_seconds deep_sleep_seconds light_sleep_seconds "
        "rem_sleep_seconds awake_seconds efficiency id google_data_point_id provider "
        "source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "steps": (
        "start_time end_time count id google_data_point_id provider source_record_id device "
        "source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
    "temperature": (
        "timestamp metric_type celsius baseline_celsius id google_data_point_id provider "
        "source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "user_profile": "id sex created_at updated_at",
    "vo2_max": (
        "timestamp metric_type ml_per_kg_min fitness_level id google_data_point_id provider "
        "source_record_id device source_timezone is_quarantined quarantine_reason "
        "created_at updated_at"
    ),
    "webhook_batch_items": "batch_hash ordinal element_hash created_at updated_at",
    "webhook_events": (
        "payload_hash data_type health_user_id operation raw_json raw_body "
        "signature_verified_at element_count failure_count last_error processed_at "
        "created_at updated_at"
    ),
    "webhook_notifications": (
        "element_hash raw_json data_type health_user_id operation intervals is_valid status "
        "attempt_count sync_attempt_count sync_success_count validation_error last_error "
        "processed_at created_at updated_at"
    ),
    "weight": (
        "timestamp kilograms id google_data_point_id provider source_record_id device "
        "source_timezone is_quarantined quarantine_reason created_at updated_at"
    ),
}
