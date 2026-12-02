"""Merge qualified plugin and host device identities while retaining every original report."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.core.plugin_types import CandidateKey, DeviceCandidate, DeviceMerge, ReadWindow
from app.services import readers

if TYPE_CHECKING:
    from app.services.readers.plugin_reading import BoundReader, PluginReaders


@dataclass(frozen=True)
class DeviceView:
    group: DeviceMerge
    reports: tuple[DeviceCandidate, ...]


def device_names(device: DeviceCandidate) -> frozenset[str]:
    return frozenset(
        normalized
        for name in (device.name, *device.previous_names)
        if (normalized := " ".join(name.casefold().split()))
    )


def device_group(primary: CandidateKey, devices: Sequence[DeviceCandidate]) -> DeviceMerge:
    return DeviceMerge(
        primary,
        tuple(d.identity for d in devices),
        tuple(dict.fromkeys(d.identity.provider for d in devices)),
        max((d.last_data for d in devices if d.last_data is not None), default=None),
    )


def match_relayed_devices(
    devices: Sequence[DeviceCandidate], source: str, direct: str, relay: str
) -> tuple[DeviceMerge, ...]:
    """Match reviewed source/provider pairs; distinct platforms cannot share a group."""
    relayed = sorted(
        (d for d in devices if (d.identity.source, d.identity.provider) == (source, relay)),
        key=lambda d: d.identity,
    )
    by_name: dict[str, list[DeviceCandidate]] = {}
    for device in relayed:
        for name in device_names(device):
            by_name.setdefault(name, []).append(device)
    groups: dict[CandidateKey, list[DeviceCandidate]] = {}
    for device in sorted(devices, key=lambda d: d.identity):
        if (device.identity.source, device.identity.provider) != (source, direct):
            continue
        matches = {d.identity: d for name in device_names(device) for d in by_name.get(name, ())}
        if len(matches) == 1:
            key, holder = next(iter(matches.items()))
            groups.setdefault(key, [holder]).append(device)
    return tuple(device_group(key, group) for key, group in sorted(groups.items()))


def merge_device_views(
    devices: Sequence[DeviceCandidate],
    policies: Sequence[Callable[[Sequence[DeviceCandidate]], Sequence[DeviceMerge]]] = (),
) -> tuple[DeviceView, ...]:
    candidates = tuple(sorted(devices, key=lambda d: d.identity))
    return merge_device_groups(
        candidates, (group for match in policies for group in match(deepcopy(candidates)))
    )


def device_index(devices: Sequence[DeviceCandidate]) -> dict[CandidateKey, DeviceCandidate]:
    by_key = {d.identity: d for d in devices}
    if len(by_key) != len(devices):
        raise ValueError("duplicate_device_identity")
    return by_key


def checked_device_members(
    group: DeviceMerge, by_key: Mapping[CandidateKey, DeviceCandidate]
) -> set[CandidateKey]:
    members = set(group.members)
    if (
        len(members) != len(group.members)
        or group.primary not in members
        or not members <= by_key.keys()
    ):
        raise ValueError("invalid_device_members")
    expected = device_group(group.primary, [by_key[key] for key in group.members])
    if (
        len(set(group.providers)) != len(group.providers)
        or set(group.providers) != set(expected.providers)
        or group.last_data != expected.last_data
    ):
        raise ValueError("invalid_device_metadata")
    return members


def merge_device_groups(
    candidates: Sequence[DeviceCandidate], placements: Iterable[DeviceMerge]
) -> tuple[DeviceView, ...]:
    groups = DeviceGroups(candidates)
    groups.add(placements)
    return groups.views()


class DeviceGroups:
    def __init__(self, candidates: Sequence[DeviceCandidate]) -> None:
        self.by_key = device_index(candidates)
        self.groups: dict[CandidateKey, DeviceView] = {}
        self.members: set[CandidateKey] = set()

    def add(self, placements: Iterable[DeviceMerge]) -> None:
        for group in placements:
            members = checked_device_members(group, self.by_key)
            if len(members) == 1:
                continue
            if members & self.members:
                raise ValueError("conflicting_device_groups")
            self.members.update(members)
            reports = (
                self.by_key[group.primary],
                *(self.by_key[key] for key in sorted(members - {group.primary})),
            )
            self.groups[group.primary] = DeviceView(device_group(group.primary, reports), reports)

    def views(self) -> tuple[DeviceView, ...]:
        singletons = {
            key: DeviceView(device_group(key, [device]), (device,))
            for key, device in self.by_key.items()
            if key not in self.members
        }
        views = self.groups | singletons
        return tuple(views[key] for key in sorted(views))


type DevicePolicy = Callable[[Sequence[DeviceCandidate]], Sequence[DeviceMerge]]


def owned_device_groups(
    reader: BoundReader,
    placements: Sequence[DeviceMerge],
    candidates: Mapping[CandidateKey, DeviceCandidate],
    omitted: set[CandidateKey] | None = None,
) -> Iterable[DeviceMerge]:
    groups = tuple(placements)
    for group in groups:
        if len(group.members) > 1 and not any(
            reader.owns(key.source, key.provider) for key in group.members
        ):
            raise ValueError("unrelated_device_group")
    for group in groups:
        if not omitted or not checked_device_members(group, candidates) & omitted:
            yield group


async def device_views(
    registry: PluginReaders,
    window: ReadWindow,
    host_devices: Sequence[DeviceCandidate],
    host_policies: Sequence[DevicePolicy] = (),
) -> tuple[DeviceView, ...]:
    """Collect active device reports, then apply each registered ownership-scoped policy."""
    reads = await registry.read(window, "devices", Sequence[DeviceCandidate])
    extra = [(reader, item) for reader, items in reads for item in items]
    candidates = tuple(
        sorted((*host_devices, *(item for _, item in extra)), key=lambda item: item.identity)
    )
    by_key = device_index(candidates)
    policies = await registry.collect(
        window, lambda reader: reader.device_policy(candidates), remote_only=True
    )
    proposals = {id(reader): placements for reader, placements in policies}
    omitted = {item.identity for reader, item in extra if not reader.available}
    retained = tuple(item for item in candidates if item.identity not in omitted)
    groups = DeviceGroups(retained)
    groups.add(group for match in host_policies for group in match(deepcopy(retained)))
    for reader in registry.for_window(window):
        if reader.remote:
            groups.add(owned_device_groups(reader, proposals.get(id(reader), ()), by_key, omitted))
        else:
            placements = await reader.device_policy(retained)
            if placements is not readers.plugin_reading.ReadSkipped.CALL:
                groups.add(owned_device_groups(reader, placements, groups.by_key))
    return groups.views()


def host_candidate(row: dict) -> DeviceCandidate:
    def instant(key: str) -> datetime | None:

        return datetime.fromisoformat(row[key]) if row.get(key) else None

    return DeviceCandidate(
        CandidateKey(row["source_code"], row["provider"], row["id"]),
        row["name"],
        tuple(row["previous_names"]),
        model=row.get("model"),
        first_import=instant("first_seen"),
        last_import=instant("last_seen"),
        last_data=instant("last_data"),
    )


def plugin_device_row(device: DeviceCandidate) -> dict:
    types = sorted(device.record_counts)
    return {
        "id": device.identity.record_id,
        "name": device.name,
        "platform": device.identity.source,
        "provider": device.identity.provider,
        "providers": [device.identity.provider],
        "source_code": device.identity.source,
        "model": device.model,
        "form_factor": device.form_factor.upper(),
        "manufacturer": None,
        "application": None,
        "recording_method": None,
        "fingerprints": [],
        "previous_names": list(device.previous_names),
        "data_types": types,
        "data_type_count": len(types),
        "record_counts": dict(device.record_counts),
        "channels": list(device.channels),
        "first_seen": device.first_import.isoformat() if device.first_import else None,
        "last_seen": device.last_import.isoformat() if device.last_import else None,
        "last_data": device.last_data.isoformat() if device.last_data else None,
    }


async def active_devices(
    registry: PluginReaders,
    window: ReadWindow,
    rows: list[dict],
    status: Callable[[datetime | None], str],
    precedence: Callable[[str], dict[str, str]],
    host_policies: Sequence[DevicePolicy] = (),
) -> list[dict]:
    candidates = [host_candidate(row) for row in rows]
    host = {device.identity: row for device, row in zip(candidates, rows, strict=True)}
    result = []
    for view in await device_views(registry, window, candidates, host_policies):
        key = view.group.primary
        row = host.get(key)
        if row is None:
            row = plugin_device_row(view.reports[0])
            row["precedence"] = precedence(key.source)
            row["status"] = status(view.group.last_data)
        if len(view.reports) > 1:
            row["providers"] = list(view.group.providers)
            row["reports"] = [
                dict(host[d.identity]) if d.identity in host else plugin_device_row(d)
                for d in view.reports
            ]
            newest = view.group.last_data
            row["last_data"] = newest.isoformat() if newest else None
            row["status"] = status(newest)
            row["model"] = row.get("model") or next(
                (d.model for d in view.reports if d.model), None
            )
        result.append(row)
    return result
