"""Cihazlarım cards: the rows of ``device_report`` gathered into physical devices (pure).

``devices`` keeps one row per source chain, exactly as before; ``groups`` names, per card, the
rows (``members``) one physical device or account stands for. The rules read the final rows,
after the plugin merges, and use no name, identifier or value of a particular user:

- Garmin's pulled source is its own card (``connection: garmin``).
- A row that carries an Apple Health import (``APPLE`` among its providers) is its own card,
  as the import is shown today (``connection: apple_import``).
- A Google row made by Apple (manufacturer Apple, an ``com.apple.`` name or package, or a row
  named only by Apple's platform code) joins the one Apple Health card (``kind: platform``).
- The other Google rows join by their normalized name, earlier names included: case, spacing
  and a leading "Google " do not tell two devices apart.
- A Google row without a device name (no dataSource, or named only by its platform code, as
  ``build_devices`` reports it) joins the one Google card whose name holds "fitbit"; with none
  or several such cards these rows form a Google Health account card (``kind: account``).
- Any other row (a plugin's own device) is its own card without a core connection.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from app.core.providers import APPLE, GARMIN, GOOGLE, HEALTH_KIT
from app.schemas.status import DeviceConnection, DeviceGroup, DeviceGroupKind, DeviceNameKey

type Row = Mapping[str, Any]
type Status = Callable[[datetime | None], str]

APPLE_MAKERS = frozenset(("apple", "apple inc", "apple inc."))
APPLE_PACKAGE = "com.apple."
FITBIT = "fitbit"
# Strongest first: a card is the primary source of a category when one of its rows is.
RANKS = ("primary", "secondary", "unranked")


def normalized_name(name: object) -> str:
    """A device name compared without case, extra spaces or a leading "Google " brand."""
    text = " ".join(name.casefold().split()) if isinstance(name, str) else ""
    return text.removeprefix("google ")


def _names(row: Row) -> set[str]:
    return {
        name for name in map(normalized_name, (row["name"], *row.get("previous_names", ()))) if name
    }


def _instant(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None


def _edge(rows: Iterable[Row], key: str, *, latest: bool) -> str | None:
    """The earliest (or latest) instant of ``key`` among the rows, as the rows write it."""
    found = sorted(
        ((at, row[key]) for row in rows if (at := _instant(row.get(key))) is not None),
        key=lambda item: item[0],
    )
    return (found[-1] if latest else found[0])[1] if found else None


def _freshest(rows: Sequence[Row]) -> Row:
    """The member that names a card: the newest record, then the last sighting."""
    far = datetime.min.replace(tzinfo=UTC)
    return max(
        rows,
        key=lambda row: (
            _instant(row.get("last_data")) or far,
            _instant(row.get("last_seen")) or far,
        ),
    )


def _precedence(rows: Iterable[Row]) -> dict[str, str] | None:
    ranks: dict[str, list[str]] = {}
    for row in rows:
        for category, rank in (row.get("precedence") or {}).items():
            ranks.setdefault(category, []).append(rank)
    order = {rank: index for index, rank in enumerate(RANKS)}
    return {
        category: min(found, key=lambda rank: order.get(rank, len(RANKS)))
        for category, found in ranks.items()
    } or None


def _group_id(rows: Iterable[Row]) -> str:
    """Derived from the members' identities, whatever order they come in."""
    keys = sorted(f"{row.get('provider')}:{row['id']}" for row in rows)
    return sha256("\n".join(keys).encode()).hexdigest()[:12]


def _group(
    rows: Sequence[Row],
    kind: DeviceGroupKind,
    connection: DeviceConnection | None,
    status: Status,
    name_key: DeviceNameKey | None = None,
    named: Sequence[Row] = (),
) -> DeviceGroup:
    """A card of ``rows``, named after its freshest ``named`` row (all rows when none)."""
    last_data = _edge(rows, "last_data", latest=True)
    return {
        "id": _group_id(rows),
        "name": _freshest(named or rows)["name"],
        "name_key": name_key,
        "kind": kind,
        "connection": connection,
        "members": [row["id"] for row in rows],
        "data_types": sorted({value for row in rows for value in row.get("data_types", ())}),
        "first_seen": _edge(rows, "first_seen", latest=False),
        "last_seen": _edge(rows, "last_seen", latest=True),
        "last_data": last_data,
        "status": status(_instant(last_data)),
        "previous_names": sorted({name for row in rows for name in row.get("previous_names", ())}),
        "fingerprints": sorted({value for row in rows for value in row.get("fingerprints", ())}),
        "precedence": _precedence(rows),
    }


def _providers(row: Row) -> set[str]:
    return {*row.get("providers", ()), row.get("provider")} - {None}


def _apple_made(row: Row, unnamed: bool) -> bool:
    maker = normalized_name(row.get("manufacturer"))
    labels = (row["name"], row.get("application"), *row.get("previous_names", ()))
    return (
        maker in APPLE_MAKERS
        or any(isinstance(label, str) and label.startswith(APPLE_PACKAGE) for label in labels)
        or (unnamed and row.get("source_code") == HEALTH_KIT)
    )


def _by_name(rows: Iterable[Row]) -> list[list[Row]]:
    """Rows sharing any normalized name (current or earlier) are one device."""
    groups: list[tuple[set[str], list[Row]]] = []
    for row in rows:
        names, members = _names(row), [row]
        for other in [group for group in groups if group[0] & names]:
            groups.remove(other)
            names |= other[0]
            members = [*other[1], *members]
        groups.append((names, members))
    return [members for _, members in groups]


def _sort(groups: list[DeviceGroup], order: Sequence[str]) -> list[DeviceGroup]:
    """The order of ``sort_devices``: status, then the newest record, then the name."""
    rank = {status: index for index, status in enumerate(order)}
    groups.sort(key=lambda group: group["name"].casefold())
    groups.sort(key=lambda group: group["last_data"] or "", reverse=True)
    groups.sort(key=lambda group: rank.get(group["status"], len(order)))
    return groups


def build_device_groups(
    devices: Sequence[Row],
    unnamed: Collection[str],
    status: Status,
    order: Sequence[str] = (),
) -> list[DeviceGroup]:
    """The cards of the final ``devices`` rows. ``unnamed`` holds the ids of the Google rows
    named by no device or application (``build_devices``); ``status`` is the freshness rule
    of the rows; ``order`` the status order of ``sort_devices``."""
    groups: list[DeviceGroup] = []
    apple: list[Row] = []
    named: list[Row] = []
    nameless: list[Row] = []
    for row in devices:
        providers = _providers(row)
        blank = row["id"] in unnamed or row["name"] == row.get("platform")
        if APPLE in providers:
            groups.append(_group([row], "device", "apple_import", status))
        elif row.get("provider") == GARMIN:
            groups.append(_group([row], "device", "garmin", status))
        elif row.get("provider") != GOOGLE:
            groups.append(_group([row], "device", None, status))
        elif _apple_made(row, blank):
            apple.append(row)
        else:
            (nameless if blank else named).append(row)
    physical = _by_name(named)
    fitbit = [
        rows for rows in physical if any(FITBIT in name for row in rows for name in _names(row))
    ]
    if nameless and len(fitbit) == 1:
        holder = fitbit[0]
        physical = [rows for rows in physical if rows is not holder]
        groups.append(_group([*holder, *nameless], "device", "google", status, named=holder))
    elif nameless:
        groups.append(_group(nameless, "account", "google", status, "google_account"))
    groups.extend(_group(rows, "device", "google", status) for rows in physical)
    if apple:
        groups.append(_group(apple, "platform", "google", status, "apple_health"))
    return _sort(groups, order)
