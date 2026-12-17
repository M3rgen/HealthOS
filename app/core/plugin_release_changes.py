"""Compare verified release declarations without reading configuration or stored secrets."""

from collections.abc import Iterable
from typing import Literal, NotRequired, TypedDict

from app.core.plugin_manifest import canonical_package
from app.core.plugin_types import (
    Compatibility,
    Localized,
    Manifest,
    PublicReceiver,
    Publisher,
    ReadSource,
)
from app.core.plugin_versions import PluginVersion


class ValueChange[T](TypedDict):
    before: T
    after: T
    changed: bool


class ItemChanges[T](TypedDict):
    added: list[T]
    removed: list[T]


class SettingsChanges(ItemChanges[str]):
    required_changed: dict[str, ValueChange[bool]]


class ReleaseChanges(TypedDict):
    from_version: str
    to_version: str
    direction: Literal["upgrade", "downgrade"]
    health_data: ValueChange[Literal["none", "read", "write"]]
    secrets: ValueChange[bool]
    outbound_hosts: ItemChanges[str]
    purposes: ValueChange[Localized] | None
    extensions: ItemChanges[str]
    requires_packages: ItemChanges[str]
    receivers: ItemChanges[PublicReceiver]
    read_source: NotRequired[ValueChange[ReadSource | None]]
    settings: SettingsChanges
    migration_head: ValueChange[str | None]
    adds_migrations: bool
    compatibility: ValueChange[Compatibility] | None
    publisher_changed: bool
    publisher: ValueChange[Publisher] | None


def value_change[T](before: T, after: T) -> ValueChange[T]:
    return {"before": before, "after": after, "changed": before != after}


def item_changes(before: Iterable[str], after: Iterable[str]) -> ItemChanges[str]:
    old, new = set(before), set(after)
    return {"added": sorted(new - old), "removed": sorted(old - new)}


def setting_changes(before: dict, after: dict) -> SettingsChanges:
    old, new = before.get("properties", {}).keys(), after.get("properties", {}).keys()
    old_required, new_required = set(before.get("required", [])), set(after.get("required", []))
    return {
        **item_changes(old, new),
        "required_changed": {
            name: value_change(name in old_required, name in new_required)
            for name in sorted((old & new) & (old_required ^ new_required))
        },
    }


def receiver_key(receiver: PublicReceiver) -> tuple[str, str, str, str, int, int]:
    return (
        receiver["handler"],
        receiver["path"],
        receiver["method"],
        receiver["secret"],
        receiver["max_body_bytes"],
        receiver["requests_per_minute"],
    )


def receiver_changes(
    before: Iterable[PublicReceiver], after: Iterable[PublicReceiver]
) -> ItemChanges[PublicReceiver]:
    old = {receiver_key(item): item for item in before}
    new = {receiver_key(item): item for item in after}
    return {
        "added": [new[key] for key in sorted(new.keys() - old.keys())],
        "removed": [old[key] for key in sorted(old.keys() - new.keys())],
    }


def release_changes(
    before: Manifest, after: Manifest, old_publisher: Publisher, new_publisher: Publisher
) -> ReleaseChanges:
    old, new = before["permissions"], after["permissions"]
    from_version, to_version = before["version"], after["version"]
    downgrade = PluginVersion.parse(to_version) < PluginVersion.parse(from_version)
    old_head = before["migrations"]["head"] if "migrations" in before else None
    new_head = after["migrations"]["head"] if "migrations" in after else None
    purposes = value_change(old["purposes"], new["purposes"])
    compatibility = value_change(before["compatibility"], after["compatibility"])
    publisher = value_change(old_publisher, new_publisher)
    changes: ReleaseChanges = {
        "from_version": from_version,
        "to_version": to_version,
        "direction": "downgrade" if downgrade else "upgrade",
        "health_data": value_change(old["health_data"], new["health_data"]),
        "secrets": value_change(old["secrets"], new["secrets"]),
        "outbound_hosts": item_changes(old["outbound_hosts"], new["outbound_hosts"]),
        "purposes": purposes if purposes["changed"] else None,
        "extensions": item_changes(before["extensions"], after["extensions"]),
        "requires_packages": item_changes(
            map(canonical_package, before.get("requires_packages", [])),
            map(canonical_package, after.get("requires_packages", [])),
        ),
        "receivers": receiver_changes(
            before.get("public_receivers", []), after.get("public_receivers", [])
        ),
        "settings": setting_changes(
            before.get("settings_schema", {}), after.get("settings_schema", {})
        ),
        "migration_head": value_change(old_head, new_head),
        "adds_migrations": not downgrade and new_head is not None and new_head != old_head,
        "compatibility": compatibility if compatibility["changed"] else None,
        "publisher_changed": publisher["changed"],
        "publisher": publisher if publisher["changed"] else None,
    }
    if "read_source" in before or "read_source" in after:
        changes["read_source"] = value_change(before.get("read_source"), after.get("read_source"))
    return changes
