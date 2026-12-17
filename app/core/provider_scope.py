"""Provider codes identify ingestion channels, including Google Health relays (google),
Garmin Connect API (garmin), FIT imports (fit), Apple Health imports and receiver
(apple), sample data (demo), hand-entered data (manual), and plugin readers (plugin).

Scope describes the reads behind each result part, regardless of record presence.
Dashboard daily covers days, profile and charts; dashboard day values covers the
steps and sleep value days in coverage. Derived daily covers the derived card.
Interpretation surfaces cover daily baseline, analysis, relationships and sleep,
intraday summaries, physiology, longitudinal measurements, and workout sessions.
Archive inventory covers raw stream counts and bounds; archive records covers a raw
page for one data type. Coverage presence covers regimes, exclusions, retrieval and
other metrics' value days. Device inventory covers archived devices. Analytics views
cover the normalized projections backed by Google's raw archive.
Context journal covers the user's own context statements.

Exclusions distinguish providers the surface does not read, an unselected Apple
source, a FIT archive without a daily reader, no active plugin reader for the
surface, and providers outside the requested data type or metric.
"""

from collections.abc import Iterable, Mapping
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE

VERSION = "provider_scope/1"
Provider = Literal["google", "garmin", "fit", "apple", "demo", "manual", "plugin"]
Reason = Literal[
    "not_read_by_surface",
    "source_not_selected",
    "no_daily_reader",
    "no_active_plugin_reader",
    "outside_requested_data_type",
    "outside_requested_provider",
]
Surface = Literal[
    "dashboard_daily",
    "dashboard_day_values",
    "derived_daily",
    "interpretation_daily",
    "interpretation_selection",
    "interpretation_intraday",
    "interpretation_physiology",
    "interpretation_longitudinal",
    "interpretation_sessions",
    "archive_inventory",
    "archive_records",
    "coverage_presence",
    "device_inventory",
    "analytics_views",
    "context_journal",
]
PROVIDERS: tuple[Provider, ...] = get_args(Provider)
REASONS: tuple[Reason, ...] = get_args(Reason)
SURFACES: tuple[Surface, ...] = get_args(Surface)

STATIC_READS: dict[Surface, frozenset[Provider]] = {
    "interpretation_daily": frozenset({"google"}),
    "interpretation_intraday": frozenset({"google"}),
    "interpretation_physiology": frozenset({"google"}),
    "interpretation_longitudinal": frozenset({"google", "manual"}),
    "interpretation_sessions": frozenset({"google", "manual"}),
    "archive_inventory": frozenset({"google", "fit"}),
    "analytics_views": frozenset({"google"}),
    "context_journal": frozenset({"manual"}),
}
ACTION_SURFACES: dict[str, Surface] = {
    "baseline": "interpretation_daily",
    "analyze": "interpretation_daily",
    "relationship": "interpretation_daily",
    "sleep": "interpretation_daily",
    "intraday": "interpretation_intraday",
    "physiology": "interpretation_physiology",
    "longitudinal": "interpretation_longitudinal",
    "sessions": "interpretation_sessions",
}
_ARCHIVES: tuple[Provider, ...] = ("google", "garmin", "fit", "apple", "demo")
_FIT_TYPES = frozenset({FIT_FILE.name, FIT_EXERCISE.name, FIT_HEART_RATE.name})


class Exclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider
    reason: Reason


class ScopePart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    surface: Surface
    included: list[Provider]
    excluded: list[Exclusion]


class ProviderScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["provider_scope/1"] = VERSION
    parts: list[ScopePart]


def part(
    surface: Surface, included: Iterable[Provider], reasons: Mapping[Provider, Reason] | None = None
) -> ScopePart:
    selected = frozenset(included)
    exclusions = reasons or {}
    return ScopePart(
        surface=surface,
        included=[provider for provider in PROVIDERS if provider in selected],
        excluded=[
            Exclusion(provider=provider, reason=exclusions.get(provider, "not_read_by_surface"))
            for provider in PROVIDERS
            if provider not in selected
        ],
    )


def static_part(surface: Surface) -> ScopePart:
    return part(surface, STATIC_READS[surface])


def interpretation_scope(action: str) -> ProviderScope:
    return provider_scope(static_part(ACTION_SURFACES[action]))


def daily_interpretation_scope(
    archives: Iterable[str], *, legacy_google: bool, selection: bool = False
) -> ProviderScope:
    active = frozenset(archives)
    return provider_scope(
        part(
            "interpretation_selection" if selection else "interpretation_daily",
            (
                provider
                for provider in (*_ARCHIVES, "plugin")
                if provider in active or (legacy_google and provider == "google")
            ),
            {"apple": "source_not_selected", "fit": "no_daily_reader"},
        )
    )


def records_part(data_type: str | None) -> ScopePart:
    if data_type in _FIT_TYPES:
        return part("archive_records", ("fit",), {"google": "outside_requested_data_type"})
    return part("archive_records", ("google",), {"fit": "outside_requested_data_type"})


def coverage_presence_part(*, google: bool, manual: bool) -> ScopePart:
    selected: dict[Provider, bool] = {"google": google, "manual": manual}
    return part(
        "coverage_presence",
        (provider for provider, read in selected.items() if read),
        dict.fromkeys(selected, "outside_requested_data_type"),
    )


def dashboard_part(
    surface: Literal["dashboard_daily", "dashboard_day_values"],
    archives: Iterable[tuple[str, bool]],
    *,
    plugin_reader: bool,
) -> ScopePart:
    daily = dict(archives)
    if unknown := daily.keys() - set(_ARCHIVES):
        raise ValueError(f"Undeclared dashboard archives: {sorted(unknown)}")
    included: set[Provider] = {
        provider for provider in _ARCHIVES if provider in daily and daily[provider]
    }
    reasons: dict[Provider, Reason] = {
        "apple": "source_not_selected",
        "plugin": "no_active_plugin_reader",
    }
    if surface == "dashboard_daily":
        included.update(provider for provider in _ARCHIVES if provider in daily)
        included.add("manual")
    else:
        reasons["fit"] = "no_daily_reader"
    if plugin_reader:
        included.add("plugin")
    return part(surface, included, reasons)


def derived_part(archives: Iterable[tuple[str, bool]]) -> ScopePart:
    daily = dict(archives)
    if unknown := daily.keys() - set(_ARCHIVES):
        raise ValueError(f"Undeclared derived archives: {sorted(unknown)}")
    return part(
        "derived_daily",
        ("manual", *(provider for provider in _ARCHIVES if daily.get(provider))),
        {"apple": "source_not_selected", "fit": "no_daily_reader"},
    )


def device_part(*, plugin_reader: bool) -> ScopePart:
    included: set[Provider] = {"google", "garmin", "fit", "apple"}
    if plugin_reader:
        included.add("plugin")
    return part("device_inventory", included, {"plugin": "no_active_plugin_reader"})


def provider_scope(*parts: ScopePart) -> ProviderScope:
    return ProviderScope(parts=list(parts))
