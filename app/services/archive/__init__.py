"""Public archive service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        archive_verification,
        civil_index_verification,
        context_journal,
        manual_flags,
        normalization,
        package,
        pending_misses,
        plugin_adoption,
        plugin_payloads,
        plugin_records,
        plugin_streams,
        provider_verification,
        raw_history,
        raw_history_import,
        raw_history_source,
        raw_history_timeline,
        raw_history_types,
        raw_history_verification,
        raw_history_writing,
        raw_rejections,
        responses,
        sleep_choices,
        source_deletions,
        storage,
        storage_context,
    )
    from .context_journal import MAX_WINDOW as MAX_WINDOW
    from .context_journal import JournalEntryView as JournalEntryView
    from .context_journal import JournalLabelView as JournalLabelView
    from .context_journal import JournalRefused as JournalRefused
    from .context_journal import Statement as Statement
    from .context_journal import add_label as add_label
    from .context_journal import journal_entries as journal_entries
    from .context_journal import journal_labels as journal_labels
    from .context_journal import record_statement as record_statement
    from .context_journal import withdraw as withdraw
    from .manual_flags import active_flags as active_flags
    from .manual_flags import excluded_measurements as excluded_measurements
    from .manual_flags import record_flag as record_flag
    from .normalization import normalize as normalize
    from .package.encode import ByteSource as ByteSource
    from .package.encode import JsonText as JsonText
    from .package.encode import compact_json as compact_json
    from .package.load import INERT_REGISTRY as INERT_REGISTRY
    from .package.rebuild_contract import CacheProof as CacheProof
    from .package.rebuild_contract import RebuildContractError as RebuildContractError
    from .package.rebuild_contract import ReplayAdapters as ReplayAdapters
    from .package.rebuild_contract import ReplayInputUnavailable as ReplayInputUnavailable
    from .package.rebuild_contract import archived_receipt as archived_receipt
    from .package.rebuild_contract import validate_legacy as validate_legacy
    from .package.rebuild_normalized import RebuildError as RebuildError
    from .package.semantic_json import array_items as array_items
    from .package.semantic_json import json_digest as json_digest
    from .package.semantic_json import value_digest as value_digest
    from .plugin_adoption import LegacyArchive as LegacyArchive
    from .plugin_adoption import verify_record_digest as verify_record_digest
    from .plugin_payloads import BYTE_LIMIT as BYTE_LIMIT
    from .plugin_payloads import KEPT_HEADERS as KEPT_HEADERS
    from .plugin_payloads import PayloadMetadata as PayloadMetadata
    from .plugin_payloads import PluginArchiveError as PluginArchiveError
    from .plugin_payloads import archive_headers as archive_headers
    from .plugin_payloads import store_payload as store_payload
    from .plugin_records import RECORDS_PER_BATCH as RECORDS_PER_BATCH
    from .plugin_records import ArchiveContext as ArchiveContext
    from .plugin_records import PluginArchive as PluginArchive
    from .plugin_records import PluginArchiveBatch as PluginArchiveBatch
    from .plugin_records import archive_replay_metadata as archive_replay_metadata
    from .plugin_records import replay_query as replay_query
    from .plugin_records import replay_record as replay_record
    from .plugin_streams import CHUNK_BYTES as CHUNK_BYTES
    from .plugin_streams import StreamIdentity as StreamIdentity
    from .plugin_streams import finalize_incomplete as finalize_incomplete
    from .raw_rejections import rejected_count as rejected_count
    from .raw_rejections import summary as summary
    from .sleep_choices import SleepChoice as SleepChoice
    from .sleep_choices import SleepChoiceScope as SleepChoiceScope
    from .sleep_choices import StoredChoice as StoredChoice
    from .sleep_choices import choice_events as choice_events
    from .sleep_choices import hold_choice_writer as hold_choice_writer
    from .sleep_choices import latest_choice_events as latest_choice_events
    from .sleep_choices import record_choice as record_choice
    from .source_deletions import SyncRules as SyncRules
    from .source_deletions import mark_source_deletions as mark_source_deletions
    from .storage import StoreStats as StoreStats
    from .storage import store_page as store_page
    from .storage import store_records as store_records

__all__ = [
    "archive_verification",
    "civil_index_verification",
    "context_journal",
    "manual_flags",
    "normalization",
    "package",
    "pending_misses",
    "plugin_adoption",
    "plugin_payloads",
    "plugin_records",
    "plugin_streams",
    "provider_verification",
    "raw_history",
    "raw_history_import",
    "raw_history_source",
    "raw_history_timeline",
    "raw_history_types",
    "raw_history_verification",
    "raw_history_writing",
    "raw_rejections",
    "responses",
    "sleep_choices",
    "source_deletions",
    "storage",
    "storage_context",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "MAX_WINDOW": "context_journal",
    "JournalEntryView": "context_journal",
    "JournalLabelView": "context_journal",
    "JournalRefused": "context_journal",
    "Statement": "context_journal",
    "add_label": "context_journal",
    "journal_entries": "context_journal",
    "journal_labels": "context_journal",
    "record_statement": "context_journal",
    "withdraw": "context_journal",
    "active_flags": "manual_flags",
    "excluded_measurements": "manual_flags",
    "record_flag": "manual_flags",
    "normalize": "normalization",
    "ByteSource": "package.encode",
    "JsonText": "package.encode",
    "compact_json": "package.encode",
    "INERT_REGISTRY": "package.load",
    "CacheProof": "package.rebuild_contract",
    "RebuildContractError": "package.rebuild_contract",
    "ReplayAdapters": "package.rebuild_contract",
    "ReplayInputUnavailable": "package.rebuild_contract",
    "archived_receipt": "package.rebuild_contract",
    "validate_legacy": "package.rebuild_contract",
    "RebuildError": "package.rebuild_normalized",
    "array_items": "package.semantic_json",
    "json_digest": "package.semantic_json",
    "value_digest": "package.semantic_json",
    "LegacyArchive": "plugin_adoption",
    "verify_record_digest": "plugin_adoption",
    "PluginArchiveError": "plugin_payloads",
    "ArchiveContext": "plugin_records",
    "replay_query": "plugin_records",
    "replay_record": "plugin_records",
    "CHUNK_BYTES": "plugin_streams",
    "StreamIdentity": "plugin_streams",
    "finalize_incomplete": "plugin_streams",
    "BYTE_LIMIT": "plugin_payloads",
    "KEPT_HEADERS": "plugin_payloads",
    "archive_replay_metadata": "plugin_records",
    "archive_headers": "plugin_payloads",
    "PayloadMetadata": "plugin_payloads",
    "store_payload": "plugin_payloads",
    "RECORDS_PER_BATCH": "plugin_records",
    "PluginArchive": "plugin_records",
    "PluginArchiveBatch": "plugin_records",
    "rejected_count": "raw_rejections",
    "summary": "raw_rejections",
    "hold_choice_writer": "sleep_choices",
    "choice_events": "sleep_choices",
    "SleepChoice": "sleep_choices",
    "SleepChoiceScope": "sleep_choices",
    "StoredChoice": "sleep_choices",
    "latest_choice_events": "sleep_choices",
    "record_choice": "sleep_choices",
    "mark_source_deletions": "source_deletions",
    "SyncRules": "source_deletions",
    "StoreStats": "storage",
    "store_page": "storage",
    "store_records": "storage",
}


def __getattr__(name: str) -> Any:
    if name in _CONTRACT:
        # Not cached: like ``from .module import name`` inside a function, every access reads
        # the module's current attribute.
        return getattr(import_module(f"{__name__}.{_CONTRACT[name]}"), name)
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f"{__name__}.{name}")
    globals()[name] = module
    return module
