"""The user's devices (Cihazlarım): every source the archive has seen, one entry per device.

A device is the set of source fingerprints joined by live chain links (``raw_source_chains``
as ``Chains.members`` reads them), across every data type: "Google Fitbit Air" and "Fitbit
Air" are one watch. The entry carries the newest form's name, the physical time of its newest
record over all its data types (``raw_source_sightings.newest_record_at``) and a freshness
status derived from it. The Garmin source (``garmin_raw_records``, pulled rather than seen
through Google) is one more entry when the archive holds its records. Every entry says, per
category, whether the device is the primary or a secondary source under the precedence
policy (app/services/identities/source_precedence.py). Read-only; nothing here writes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.google_health.client import GoogleHealthError
from app.google_health.oauth import OAuthError
from app.models.identity_tables import RawSourceSighting
from app.parsers.identity import stable_package
from app.schemas.status import DeviceReport
from app.services.identities import (
    ACTIVITY,
    GARMIN,
    GOOGLE,
    HEALTH,
    Chains,
    Policy,
    Span,
    google_source,
    load_chains,
)
from app.services.providers import archive_summary

from .active_readers import archive_window, current_readers
from .apple_devices import apple_device_rows, relayed_apple_devices
from .device_groups import build_device_groups, normalized_name
from .plugin_devices import active_devices

DEFAULT_CONNECTED_HOURS = 48
DEFAULT_DELAYED_DAYS = 7
CONNECTED, DELAYED, DISCONNECTED = "bagli", "gecikmeli", "kopuk"
STATUSES = (CONNECTED, DELAYED, DISCONNECTED)
GOOGLE_OK, GOOGLE_UNAVAILABLE, GOOGLE_NOT_QUERIED = "ok", "unavailable", "not_queried"
GARMIN_OK, GARMIN_OFF = "ok", "off"


@dataclass(frozen=True)
class Thresholds:
    connected_hours: int = DEFAULT_CONNECTED_HOURS
    delayed_days: int = DEFAULT_DELAYED_DAYS

    def status(self, newest: datetime | None, now: datetime) -> str:
        """``bagli`` while the newest record is at most ``connected_hours`` old, ``gecikmeli``
        up to ``delayed_days``, ``kopuk`` after that (or with no dated record at all)."""
        if newest is None:
            return DISCONNECTED
        age = now - newest
        if age <= timedelta(hours=self.connected_hours):
            return CONNECTED
        if age <= timedelta(days=self.delayed_days):
            return DELAYED
        return DISCONNECTED

    def as_dict(self) -> dict[str, int]:
        return {"connected_hours": self.connected_hours, "delayed_days": self.delayed_days}


DEFAULT_THRESHOLDS = Thresholds()


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def display_name(span: Span) -> str:
    """What the user calls the source: the device's display name, else its application
    package (without Google's per-install suffix), else the platform, else the report label."""
    source = _object(span.data_source)
    device, application = _object(source.get("device")), _object(source.get("application"))
    package = stable_package(application.get("packageName"))
    return (
        _text(device.get("displayName"))
        or _text(package)
        or _text(source.get("platform"))
        or span.label
    )


def _components(chains_by_type: Mapping[str, Chains]) -> list[frozenset[str]]:
    """Fingerprints joined by live links in any data type form one device (a fingerprint is
    the hash of the dataSource, so one source has the same fingerprint in every data type)."""
    parent: dict[str, str] = {}

    def find(name: str) -> str:
        while parent.setdefault(name, name) != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for chains in chains_by_type.values():
        for fingerprint in chains.spans:
            root = find(fingerprint)
            for member in chains.members(fingerprint):
                other = find(member)
                if other != root:
                    parent[other] = root
    groups: dict[str, set[str]] = {}
    for name in parent:
        groups.setdefault(find(name), set()).add(name)
    return sorted((frozenset(group) for group in groups.values()), key=min)


def _latest_form(
    members: Iterable[str], forms: Mapping[str, list[tuple[str, Span]]], old: set[str]
) -> Span:
    """The newest form of the device: among the forms no live link continues, the one seen
    last (ties: the one with the newest record)."""
    candidates = [name for name in members if name in forms and name not in old]
    if not candidates:
        candidates = [name for name in members if name in forms]
    far_past = datetime.min.replace(tzinfo=UTC)

    def freshness(name: str) -> tuple[datetime, datetime]:
        spans = [span for _, span in forms[name]]
        return (
            max(span.last for span in spans),
            max((span.newest or far_past) for span in spans),
        )

    best = max(candidates, key=freshness)
    return max((span for _, span in forms[best]), key=lambda span: span.last)


def precedence(source_code: str, policy: Policy) -> dict[str, str]:
    """Per category, the device's standing under the policy (primary/secondary/unranked)."""
    return {kind: policy.priority(source_code, kind) for kind in (ACTIVITY, HEALTH)}


def garmin_device(
    summary: Mapping[str, Any],
    *,
    name: str,
    now: datetime,
    policy: Policy,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """The Cihazlarım entry of the Garmin source from ``garmin_readers.archive_summary``.
    ``last_seen`` is the last successful pull, ``last_data`` the newest normalized record."""
    newest = summary.get("last_data")
    seen = summary.get("last_pull") or summary["first_seen"]
    return {
        "id": "garmin",
        "name": name,
        "platform": GARMIN,
        "provider": GARMIN,
        "source_code": GARMIN,
        "form_factor": "WATCH",
        "manufacturer": "Garmin",
        "application": None,
        "recording_method": None,
        "previous_names": [],
        "fingerprints": [],
        "data_types": list(summary["data_types"]),
        "data_type_count": len(summary["data_types"]),
        "first_seen": summary["first_seen"].isoformat(),
        "last_seen": seen.isoformat(),
        "last_data": newest.isoformat() if newest is not None else None,
        "garmin_last_pull": summary["last_pull"].isoformat() if summary.get("last_pull") else None,
        "status": thresholds.status(newest, now),
        "precedence": precedence(GARMIN, policy),
        "activity_files": summary.get("activity_files"),
    }


def sort_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Connected first; within a status the freshest device first (UTC ISO strings sort as
    instants), a device without a dated record last; the sorts are stable."""
    order = {status: index for index, status in enumerate(STATUSES)}
    devices.sort(key=lambda item: item["name"].casefold())
    devices.sort(key=lambda item: item["last_data"] or "", reverse=True)
    devices.sort(key=lambda item: order[item["status"]])
    return devices


def build_devices(
    chains_by_type: Mapping[str, Chains],
    *,
    now: datetime,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    policy: Policy | None = None,
    unnamed: set[str] | None = None,
) -> list[dict[str, Any]]:
    """One entry per device from the loaded chains of every data type (pure; the loading is
    ``load_device_chains``). Sorted by status, then by the newest record, then by name.
    ``unnamed`` collects the ids of the entries no device or application names (no dataSource,
    or one that says only its platform); the cards (``device_groups``) read it."""
    policy = policy or Policy.from_settings()
    forms: dict[str, list[tuple[str, Span]]] = {}
    old: set[str] = set()
    for data_type, chains in chains_by_type.items():
        for fingerprint, span in chains.spans.items():
            forms.setdefault(fingerprint, []).append((data_type, span))
        old.update(chains.following)
    devices = []
    for members in _components(chains_by_type):
        spans = [span for name in members for _, span in forms.get(name, ())]
        if not spans:
            continue
        latest = _latest_form(members, forms, old)
        device_id = min(members)[:12]
        source = _object(latest.data_source)
        device, application = _object(source.get("device")), _object(source.get("application"))
        if unnamed is not None and not (
            _text(device.get("displayName"))
            or _text(stable_package(application.get("packageName")))
        ):
            unnamed.add(device_id)
        name = display_name(latest)
        newest = max((span.newest for span in spans if span.newest is not None), default=None)
        data_types = sorted({data_type for member in members for data_type, _ in forms[member]})
        previous = sorted(
            {
                display_name(span)
                for member in members
                for _, span in forms[member]
                if display_name(span) != name
            }
        )
        devices.append(
            {
                "id": device_id,
                "name": name,
                "platform": _text(source.get("platform")),
                "provider": GOOGLE,
                "source_code": google_source(source.get("platform")),
                "form_factor": _text(device.get("formFactor")),
                "manufacturer": _text(device.get("manufacturer")),
                "application": _text(stable_package(application.get("packageName"))),
                "recording_method": _text(source.get("recordingMethod")),
                "previous_names": previous,
                "fingerprints": sorted(member[:12] for member in members),
                "data_types": data_types,
                "data_type_count": len(data_types),
                "first_seen": min(span.first for span in spans).isoformat(),
                "last_seen": max(span.last for span in spans).isoformat(),
                "last_data": newest.isoformat() if newest is not None else None,
                "status": thresholds.status(newest, now),
                "precedence": precedence(google_source(source.get("platform")), policy),
            }
        )
    return sort_devices(devices)


async def load_device_chains(session: AsyncSession) -> dict[str, Chains]:
    """The chains (links, decisions and sighting spans) of every data type that has a
    sighting; the input of ``build_devices``."""
    data_types = (
        await session.scalars(
            select(RawSourceSighting.data_type).distinct().order_by(RawSourceSighting.data_type)
        )
    ).all()
    return {data_type: await load_chains(session, data_type) for data_type in data_types}


def _matches(device: Mapping[str, Any], paired: Mapping[str, Any]) -> bool:
    """A paired Google device is this archive device when their names agree after dropping
    brand prefixes, or one name contains the other ("Fitbit Air" and "Google Fitbit Air")."""
    names = {normalized_name(name) for name in (device["name"], *device["previous_names"])}
    other = normalized_name(paired.get("name"))
    if not other:
        return False
    return any(name and (name == other or name in other or other in name) for name in names)


def attach_google(
    devices: list[dict[str, Any]], paired: Iterable[Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    """Add ``google_last_sync`` (and the paired device type) to the archive devices Google
    lists as paired; the paired devices no archive device matches are returned apart."""
    unmatched: list[dict[str, Any]] = []
    for item in paired or ():
        found = [device for device in devices if _matches(device, item)]
        if not found:
            unmatched.append(dict(item))
            continue
        for device in found:
            device["google_last_sync"] = item.get("last_sync_time")
            device["google_device_type"] = item.get("device_type")
    return unmatched


async def device_report(
    session: AsyncSession,
    *,
    paired_devices: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    now: datetime | None = None,
    policy: Policy | None = None,
    garmin_name: str = "Garmin",
) -> DeviceReport:
    """The Cihazlarım card: the archive's devices, with Google's paired-device sync times when
    ``paired_devices`` (an awaitable factory, ``DiscoveryService.devices``) answers. A Google
    failure never hides the archive: ``google`` is ``unavailable`` and the devices still come.
    The Garmin source is listed (``garmin: ok``) when the archive holds Garmin records.
    """
    snapshot = current_readers()
    now = now or datetime.now(UTC)
    policy = policy or Policy.from_settings()
    unnamed: set[str] = set()
    devices = build_devices(
        await load_device_chains(session),
        now=now,
        thresholds=thresholds,
        policy=policy,
        unnamed=unnamed,
    )
    garmin, summary = GARMIN_OFF, await archive_summary(session, now)
    if summary is not None:
        garmin = GARMIN_OK
        devices.append(
            garmin_device(summary, name=garmin_name, now=now, policy=policy, thresholds=thresholds)
        )
        sort_devices(devices)
    google, paired = GOOGLE_NOT_QUERIED, None
    if paired_devices is not None:
        try:
            paired = await paired_devices()
            google = GOOGLE_OK
        except (OAuthError, GoogleHealthError):
            google = GOOGLE_UNAVAILABLE
    # Only the core archive can identify a paired Google device. A merge retains its evidence.
    unmatched = attach_google(devices, paired)
    apple_rows = await apple_device_rows(session)
    for row in apple_rows:
        newest = datetime.fromisoformat(row["last_data"]) if row["last_data"] else None
        row.update(
            status=thresholds.status(newest, now), precedence=precedence(row["source_code"], policy)
        )
    devices.extend(apple_rows)
    if apple_rows or any(
        reader.devices or reader.merge_devices for reader in snapshot.plugins.readers
    ):
        devices = sort_devices(
            await active_devices(
                snapshot.plugins,
                archive_window(now),
                devices,
                lambda newest: thresholds.status(newest, now),
                lambda source: precedence(source, policy),
                (relayed_apple_devices,) if apple_rows else (),
            )
        )
    report: DeviceReport = {
        "checked_at": now.isoformat(),
        "thresholds": thresholds.as_dict(),
        "google": google,
        "garmin": garmin,
        "precedence": policy.as_dict(),
        "devices": devices,
        # The cards read the final rows, after the plugin merges; ``devices`` stays as it was.
        "groups": build_device_groups(
            devices, unnamed, lambda newest: thresholds.status(newest, now), STATUSES
        ),
        "google_unmatched": unmatched,
        "note": (
            "Son veri, kaynağın arşivdeki en yeni kaydının fiziksel zamanı; eşitleme zamanı "
            "değil. Aynı cihazın eski adları tek satırda birleşir. Öncelik, aynı veriyi birden "
            "fazla cihaz verdiğinde hangisinin önde gösterildiğini söyler; diğerleri görünür "
            "kalır, toplanmaz."
        ),
    }
    if apple_rows:
        report["apple"] = "ok"
    if missing := snapshot.plugins.unavailable_readers("devices", "merge_devices"):
        report["unavailable_readers"] = missing
    return report
