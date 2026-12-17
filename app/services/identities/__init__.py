"""Public identities service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        analytics_views,
        deferred_deletions,
        hollow_names,
        identity,
        identity_backfill,
        identity_backfill_agreement,
        identity_backfill_chains,
        identity_backfill_linking,
        identity_backfill_planning,
        identity_backfill_reading,
        identity_backfill_reporting,
        identity_backfill_state,
        identity_backfill_stats,
        identity_common,
        identity_decisions,
        identity_options,
        identity_presence,
        identity_reconcile_window,
        identity_reconciler,
        identity_resolution,
        identity_schema,
        identity_verification,
        identity_verification_links,
        identity_writes,
        source_chain_evidence,
        source_chain_locks,
        source_chain_model,
        source_chain_repository,
        source_chain_rules,
        source_chain_state,
        source_chains,
        source_precedence,
        source_silence,
    )
    from .deferred_deletions import read_deferred_deletions as read_deferred_deletions
    from .hollow_names import link_hollow_rows as link_hollow_rows
    from .identity import resolve_ids as resolve_ids
    from .identity_common import Resolution as Resolution
    from .identity_common import among as among
    from .identity_presence import present_records as present_records
    from .identity_reconcile_window import failed_nights as failed_nights
    from .identity_reconcile_window import lock_contention as lock_contention
    from .identity_reconciler import IdentityReconciler as IdentityReconciler
    from .identity_schema import identity_tables_missing as identity_tables_missing
    from .identity_verification import verify_identities as verify_identities
    from .identity_writes import add_aliases as add_aliases
    from .identity_writes import add_links as add_links
    from .source_chain_evidence import Span as Span
    from .source_chain_locks import lock_data_type as lock_data_type
    from .source_chain_locks import try_lock_deferrals as try_lock_deferrals
    from .source_chain_model import Chains as Chains
    from .source_chain_model import joined_conflicts as joined_conflicts
    from .source_chain_repository import database_now as database_now
    from .source_chain_repository import load_chains as load_chains
    from .source_chain_repository import record_evidence as record_evidence
    from .source_chain_repository import record_sightings as record_sightings
    from .source_precedence import ACTIVITY as ACTIVITY
    from .source_precedence import GARMIN as GARMIN
    from .source_precedence import GOOGLE as GOOGLE
    from .source_precedence import HEALTH as HEALTH
    from .source_precedence import MANUAL as MANUAL
    from .source_precedence import PRIMARY as PRIMARY
    from .source_precedence import SECONDARY as SECONDARY
    from .source_precedence import Observation as Observation
    from .source_precedence import Policy as Policy
    from .source_precedence import category as category
    from .source_precedence import google_source as google_source
    from .source_precedence import google_source_of as google_source_of
    from .source_precedence import label as label
    from .source_precedence import resolve as resolve
    from .source_precedence import resolve_samples as resolve_samples
    from .source_precedence import resolve_sessions as resolve_sessions
    from .source_precedence import source_alias as source_alias
    from .source_silence import SilentSources as SilentSources
    from .source_silence import silent_sources as silent_sources

__all__ = [
    "analytics_views",
    "deferred_deletions",
    "hollow_names",
    "identity",
    "identity_backfill",
    "identity_backfill_agreement",
    "identity_backfill_chains",
    "identity_backfill_linking",
    "identity_backfill_planning",
    "identity_backfill_reading",
    "identity_backfill_reporting",
    "identity_backfill_state",
    "identity_backfill_stats",
    "identity_common",
    "identity_decisions",
    "identity_options",
    "identity_presence",
    "identity_reconcile_window",
    "identity_reconciler",
    "identity_resolution",
    "identity_schema",
    "identity_verification",
    "identity_verification_links",
    "identity_writes",
    "source_chain_evidence",
    "source_chain_locks",
    "source_chain_model",
    "source_chain_repository",
    "source_chain_rules",
    "source_chain_state",
    "source_chains",
    "source_precedence",
    "source_silence",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "read_deferred_deletions": "deferred_deletions",
    "link_hollow_rows": "hollow_names",
    "resolve_ids": "identity",
    "Resolution": "identity_common",
    "among": "identity_common",
    "present_records": "identity_presence",
    "failed_nights": "identity_reconcile_window",
    "lock_contention": "identity_reconcile_window",
    "IdentityReconciler": "identity_reconciler",
    "identity_tables_missing": "identity_schema",
    "verify_identities": "identity_verification",
    "add_aliases": "identity_writes",
    "add_links": "identity_writes",
    "Span": "source_chain_evidence",
    "lock_data_type": "source_chain_locks",
    "try_lock_deferrals": "source_chain_locks",
    "Chains": "source_chain_model",
    "joined_conflicts": "source_chain_model",
    "database_now": "source_chain_repository",
    "load_chains": "source_chain_repository",
    "record_evidence": "source_chain_repository",
    "record_sightings": "source_chain_repository",
    "ACTIVITY": "source_precedence",
    "GARMIN": "source_precedence",
    "GOOGLE": "source_precedence",
    "HEALTH": "source_precedence",
    "MANUAL": "source_precedence",
    "Observation": "source_precedence",
    "PRIMARY": "source_precedence",
    "SECONDARY": "source_precedence",
    "Policy": "source_precedence",
    "category": "source_precedence",
    "google_source": "source_precedence",
    "google_source_of": "source_precedence",
    "label": "source_precedence",
    "resolve": "source_precedence",
    "resolve_samples": "source_precedence",
    "resolve_sessions": "source_precedence",
    "source_alias": "source_precedence",
    "SilentSources": "source_silence",
    "silent_sources": "source_silence",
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
