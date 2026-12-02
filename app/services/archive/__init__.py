"""Public archive service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        archive_verification,
        manual_flags,
        normalization,
        pending_misses,
        plugin_adoption,
        plugin_payloads,
        plugin_records,
        plugin_streams,
        raw_history,
        raw_history_import,
        raw_history_source,
        raw_history_timeline,
        raw_history_types,
        raw_history_verification,
        raw_history_writing,
        raw_rejections,
        responses,
        source_deletions,
        storage,
        storage_context,
    )
    from .manual_flags import active_flags as active_flags
    from .manual_flags import excluded_measurements as excluded_measurements
    from .manual_flags import record_flag as record_flag
    from .normalization import normalize as normalize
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
    from .plugin_records import replay_query as replay_query
    from .plugin_records import replay_record as replay_record
    from .plugin_streams import CHUNK_BYTES as CHUNK_BYTES
    from .plugin_streams import StreamIdentity as StreamIdentity
    from .plugin_streams import finalize_incomplete as finalize_incomplete
    from .raw_rejections import rejected_count as rejected_count
    from .raw_rejections import summary as summary
    from .source_deletions import SyncRules as SyncRules
    from .source_deletions import mark_source_deletions as mark_source_deletions
    from .storage import StoreStats as StoreStats
    from .storage import store_page as store_page
    from .storage import store_records as store_records

__all__ = [
    "archive_verification",
    "manual_flags",
    "normalization",
    "pending_misses",
    "plugin_adoption",
    "plugin_payloads",
    "plugin_records",
    "plugin_streams",
    "raw_history",
    "raw_history_import",
    "raw_history_source",
    "raw_history_timeline",
    "raw_history_types",
    "raw_history_verification",
    "raw_history_writing",
    "raw_rejections",
    "responses",
    "source_deletions",
    "storage",
    "storage_context",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "active_flags": "manual_flags",
    "excluded_measurements": "manual_flags",
    "record_flag": "manual_flags",
    "normalize": "normalization",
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
    "archive_headers": "plugin_payloads",
    "PayloadMetadata": "plugin_payloads",
    "store_payload": "plugin_payloads",
    "RECORDS_PER_BATCH": "plugin_records",
    "PluginArchive": "plugin_records",
    "PluginArchiveBatch": "plugin_records",
    "rejected_count": "raw_rejections",
    "summary": "raw_rejections",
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
