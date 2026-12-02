"""Cihazlarım cards: the device rows gathered into physical devices (device_groups.py).

Every row, name and value here is invented; none is a real source of any account."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import permutations

from test_devices import NOW, chains, span

from app.services.dashboard_views.device_groups import build_device_groups, normalized_name
from app.services.dashboard_views.devices import (
    CONNECTED,
    DEFAULT_THRESHOLDS,
    DELAYED,
    DISCONNECTED,
    STATUSES,
    build_devices,
)
from app.services.identities.source_chain_evidence import Span


def status(newest: datetime | None) -> str:
    return DEFAULT_THRESHOLDS.status(newest, NOW)


def at(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def google(
    key: str,
    name: str,
    types: list[str],
    *,
    newest: float | None = 1,
    manufacturer: str | None = None,
    platform: str | None = None,
    **extra,
) -> dict:
    return {
        "id": key,
        "name": name,
        "platform": platform,
        "provider": "GOOGLE",
        "source_code": platform or "GOOGLE",
        "manufacturer": manufacturer,
        "application": None,
        "previous_names": [],
        "fingerprints": [key],
        "data_types": types,
        "data_type_count": len(types),
        "first_seen": at(900),
        "last_seen": at(newest or 2000),
        "last_data": at(newest) if newest is not None else None,
        "status": status(None if newest is None else NOW - timedelta(hours=newest)),
        "precedence": {"activity": "secondary", "health": "primary"},
        **extra,
    }


def garmin() -> dict:
    return {
        **google("garmin", "Synthetic Runner 100", ["steps", "sleep"], newest=3),
        "provider": "GARMIN",
        "platform": "GARMIN",
        "source_code": "GARMIN",
        "manufacturer": "Garmin",
        "fingerprints": [],
        "precedence": {"activity": "primary", "health": "secondary"},
    }


def seven() -> tuple[list[dict], set[str]]:
    """The shape of a live report with invented values: a source-less row, two rows of one
    watch, a row named only by its platform code, two Apple rows relayed by Google and the
    pulled Garmin watch."""
    rows = [
        google("a00000000001", "(no dataSource)", ["body-fat", "weight"], newest=5),
        google(
            "a00000000002",
            "Fitbit Example Air",
            ["distance", "sleep"],
            newest=1,
            platform="FITBIT",
        ),
        google(
            "a00000000003",
            "fitbit example  AIR",
            ["exercise", "vo2-max"],
            newest=30,
            platform="FITBIT",
        ),
        google(
            "a00000000004", "FITBIT", ["time-in-heart-rate-zone"], newest=200, platform="FITBIT"
        ),
        google(
            "a00000000005",
            "com.apple.workout",
            ["oxygen-saturation"],
            newest=60,
            manufacturer="Apple Inc.",
        ),
        garmin(),
        google(
            "a00000000007",
            "com.apple.mindfulsession",
            ["mindfulness-session"],
            newest=400,
            manufacturer="Apple Inc.",
        ),
    ]
    return rows, {"a00000000001"}


def cards(rows: list[dict], unnamed: set[str] = frozenset()) -> list[dict]:
    return build_device_groups(rows, unnamed, status, STATUSES)


def test_seven_rows_become_three_cards():
    rows, unnamed = seven()
    before = repr(rows)
    found = cards(rows, unnamed)
    assert repr(rows) == before  # the rows are read, never changed
    assert [(g["name"], g["name_key"], g["kind"], g["connection"]) for g in found] == [
        ("Fitbit Example Air", None, "device", "google"),
        ("Synthetic Runner 100", None, "device", "garmin"),
        ("com.apple.workout", "apple_health", "platform", "google"),
    ]
    watch, runner, apple = found
    assert sorted(watch["members"]) == [
        "a00000000001",
        "a00000000002",
        "a00000000003",
        "a00000000004",
    ]
    assert watch["data_types"] == [
        "body-fat",
        "distance",
        "exercise",
        "sleep",
        "time-in-heart-rate-zone",
        "vo2-max",
        "weight",
    ]
    assert watch["last_data"] == at(1) and watch["status"] == CONNECTED
    assert watch["first_seen"] == at(900) and watch["last_seen"] == at(1)
    assert watch["fingerprints"] == ["a00000000001", "a00000000002", "a00000000003", "a00000000004"]
    assert runner["members"] == ["garmin"] and runner["precedence"]["activity"] == "primary"
    assert sorted(apple["members"]) == ["a00000000005", "a00000000007"]
    assert apple["last_data"] == at(60) and apple["status"] == DELAYED
    assert len({g["id"] for g in found}) == 3 and all(len(g["id"]) == 12 for g in found)


def test_the_card_id_does_not_depend_on_row_order():
    rows, unnamed = seven()
    expected = {g["id"]: sorted(g["members"]) for g in cards(rows, unnamed)}
    for order in list(permutations(rows))[:40]:
        assert {g["id"]: sorted(g["members"]) for g in cards(list(order), unnamed)} == expected


def test_nameless_rows_without_a_fitbit_card_form_an_account_card():
    rows = [
        google("b00000000001", "(no dataSource)", ["floors"], newest=2),
        google("b00000000002", "FITBIT", ["sedentary-period"], newest=10, platform="FITBIT"),
        google("b00000000003", "Synthetic Band", ["steps"], newest=1),
    ]
    found = cards(rows, {"b00000000001"})
    assert [(g["name_key"], g["kind"], sorted(g["members"])) for g in found] == [
        (None, "device", ["b00000000003"]),
        ("google_account", "account", ["b00000000001", "b00000000002"]),
    ]


def test_two_fitbit_cards_leave_the_nameless_rows_to_the_account():
    rows = [
        google("c00000000001", "(no dataSource)", ["floors"], newest=2),
        google("c00000000002", "Fitbit Example One", ["steps"], newest=1),
        google("c00000000003", "Google Fitbit Example Two", ["sleep"], newest=3),
    ]
    found = cards(rows, {"c00000000001"})
    assert sorted((g["kind"], tuple(g["members"])) for g in found) == [
        ("account", ("c00000000001",)),
        ("device", ("c00000000002",)),
        ("device", ("c00000000003",)),
    ]


def test_apple_is_recognized_by_a_com_apple_name_alone():
    rows = [google("d00000000001", "com.apple.synthetic", ["steps"], newest=4)]
    (card,) = cards(rows)
    assert (card["name_key"], card["kind"], card["connection"]) == (
        "apple_health",
        "platform",
        "google",
    )


def test_names_merge_by_case_spacing_brand_and_previous_names():
    assert normalized_name("  Google   Example  AIR ") == "example air"
    rows = [
        google("e00000000001", "Example Air", ["steps"], newest=1),
        google(
            "e00000000002",
            "Older Example",
            ["sleep"],
            newest=50,
            previous_names=["google example air"],
        ),
        google("e00000000003", "Example Air 2", ["weight"], newest=500),
    ]
    found = cards(rows)
    assert [sorted(g["members"]) for g in found] == [
        ["e00000000001", "e00000000002"],
        ["e00000000003"],
    ]
    assert found[0]["previous_names"] == ["google example air"]
    assert found[1]["status"] == DISCONNECTED


def test_no_rows_no_cards():
    assert cards([]) == []


def test_cards_follow_the_plugin_merges():
    """A row that a merge gave an Apple import stays its own card, as the import shows today;
    a plugin's own device is a card without a core connection; precedence keeps the strongest
    rank of a card's rows."""
    relayed = google(
        "f00000000001",
        "Example Watch",
        ["steps"],
        newest=1,
        platform="HEALTH_KIT",
        providers=["GOOGLE", "APPLE"],
        reports=[{"id": "f00000000001"}, {"id": "apple-0000000001", "provider": "APPLE"}],
    )
    plugin = {**google("example-1", "Example Scale", ["weight"], newest=20), "provider": "EXAMPLE"}
    band = google("f00000000002", "Example Band", ["steps"], newest=2)
    older = google(
        "f00000000003",
        "example band",
        ["sleep"],
        newest=90,
        precedence={"activity": "primary", "health": "unranked"},
    )
    found = cards([relayed, plugin, band, older])
    by_name = {g["name"]: g for g in found}
    assert by_name["Example Watch"]["connection"] == "apple_import"
    assert by_name["Example Watch"]["members"] == ["f00000000001"]
    assert by_name["Example Scale"]["connection"] is None
    assert by_name["Example Band"]["precedence"] == {"activity": "primary", "health": "primary"}
    assert sorted(by_name["Example Band"]["members"]) == ["f00000000002", "f00000000003"]


def test_build_devices_reports_the_rows_no_device_or_application_names():
    """Decided from the dataSource, not from the "(no dataSource)" text."""
    named = {"platform": "FITBIT", "device": {"displayName": "Example Air"}}
    platform_only = {"platform": "FITBIT", "recordingMethod": "DERIVED"}
    package = {"platform": "HEALTH_KIT", "application": {"packageName": "com.example.app"}}
    when = (NOW - timedelta(days=3), NOW - timedelta(hours=1), NOW - timedelta(hours=2))
    bare = Span(*when[:2], "bare", "(no dataSource)", True, None, when[2])
    found = chains(*((source, span(source, *when)) for source in (named, platform_only, package)))
    found.set_span("f" * 64, bare)
    unnamed: set[str] = set()
    rows = build_devices({"steps": found}, now=NOW, unnamed=unnamed)
    names = {row["id"]: row["name"] for row in rows}
    assert sorted(names[key] for key in unnamed) == ["(no dataSource)", "FITBIT"]
    assert build_devices({"steps": found}, now=NOW) == rows
    assert datetime.fromisoformat(rows[0]["last_seen"]).tzinfo == UTC


def test_a_record_named_only_by_apples_platform_code_joins_apple_health():
    """Not the Fitbit card: the platform code says Apple Health relayed it."""
    rows = [
        google("d00000000002", "Fitbit Example Air", ["steps"], newest=1, platform="FITBIT"),
        google("d00000000003", "HEALTH_KIT", ["distance"], newest=3, platform="HEALTH_KIT"),
    ]
    found = {g["kind"]: g["members"] for g in cards(rows)}
    assert found == {"device": ["d00000000002"], "platform": ["d00000000003"]}
