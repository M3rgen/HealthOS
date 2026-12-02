"""Small matching rules: a paired Google device by name, and one device's overlapping counts."""

from datetime import UTC, datetime, timedelta

from app.services.dashboard_views.devices import _matches
from app.services.providers.apple_coverage import largest_disjoint_total, merged_stream

T = datetime(2026, 5, 1, 8, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def test_a_paired_device_matches_by_name_without_brand_or_case():
    device = {"name": "Example Band", "previous_names": ["Example Band Pro"]}
    assert _matches(device, {"name": "google  example band"})
    assert _matches(device, {"name": "Example Band Pro 2"})  # one name contains the other
    assert not _matches(device, {"name": "Example Scale"})
    # A paired device without a name never matches, not even a nameless archive device.
    assert not _matches(device, {"name": None})
    assert not _matches({"name": "", "previous_names": []}, {"name": "   "})


def test_overlapping_records_of_one_device_merge_and_keep_their_counts():
    items = [
        (T, T + 10 * MINUTE, 100.0),
        (T + 5 * MINUTE, T + 20 * MINUTE, 50.0),  # overlaps: one stream, both counts
        (T + 20 * MINUTE, T + 30 * MINUTE, 10.0),  # touches: a new stream
    ]
    assert list(merged_stream(items)) == [
        (T, T + 20 * MINUTE, 150.0),
        (T + 20 * MINUTE, T + 30 * MINUTE, 10.0),
    ]


def test_the_largest_disjoint_total_prefers_two_records_over_one_overlapping_them():
    items = [
        (T, T + 10 * MINUTE, 40.0),
        (T + 10 * MINUTE, T + 20 * MINUTE, 40.0),
        (T + 5 * MINUTE, T + 15 * MINUTE, 70.0),
    ]
    assert largest_disjoint_total(items) == 80.0
