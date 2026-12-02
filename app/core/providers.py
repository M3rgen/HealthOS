"""Providers of normalized rows and the record key of a non-Google row.

A *provider* is where a normalized row came from: ``GOOGLE`` (Google Health, through
``raw_health_data``) or ``GARMIN`` (the Garmin Connect Personal API, through
``garmin_raw_records``, or Garmin FIT file imports, through namespaced ``raw_health_data``).
``FIT`` is a file import from another manufacturer, through that same namespaced archive.
``APPLE`` identifies rows derived from ``apple_raw_records``. Every normalized table carries
``provider`` and ``source_record_id`` (migration ``20261107_0025``, with ``GOOGLE`` for earlier
rows). ``google_data_point_id`` stays the table's unique record key for every row. Google keys
are resource names, ``synthetic:…`` or ``identity:…``. Garmin API and Apple keys use
``garmin_record_key(...)`` and ``apple_record_key(...)`` respectively. FIT uses distinct
``garmin-fit-*`` types and existing identity/supersession rules; its normalized
rows carry a ``fit:`` source key. Google deletion marking and coverage stay Google-only.
"""

from __future__ import annotations

GOOGLE = "GOOGLE"
GARMIN = "GARMIN"
FIT = "FIT"
APPLE = "APPLE"
HEALTH_KIT = "HEALTH_KIT"
PROVIDERS = (GOOGLE, GARMIN, FIT, APPLE)
GARMIN_KEY_PREFIX = "garmin:"
APPLE_KEY_PREFIX = "apple:"


def garmin_record_key(kind: str, key: str, *parts: str) -> str:
    """The record key of a Garmin row: the pull kind, the raw record's key (a calendar day
    or an activity id) and, for a record that yields several rows (a day's heart-rate
    samples), the part that tells them apart."""
    return ":".join((f"{GARMIN_KEY_PREFIX}{kind}", key, *parts))


def apple_record_key(channel: str, kind: str, key: str, *parts: str) -> str:
    """The Apple channel, raw record kind and key, and any parts identifying child rows."""
    return ":".join((f"{APPLE_KEY_PREFIX}{channel}", kind, key, *parts))


# Synthetic sample data (``healthos demo``, app/services/demo_archive.py): rows of the shared
# normalized tables only, never of a raw archive, since no provider returned them. Every row
# holds ``DEMO`` and a ``demo:<kind>:<key>`` record key, which no Google or Garmin key can equal;
# removing the sample deletes exactly the rows that carry both and refuses when one is mixed.
DEMO = "DEMO"
DEMO_KEY_PREFIX = "demo:"

_SOURCE_CODES = frozenset(
    ("FITBIT", GARMIN, FIT, HEALTH_KIT, "HEALTH_CONNECT", "GOOGLE_FIT", GOOGLE, "MANUAL", DEMO)
)


def known_source(source: str) -> bool:
    return source in _SOURCE_CODES


def demo_record_key(kind: str, key: str, *parts: str) -> str:
    """The record key of a sample row: the kind, the calendar day and, for a day with several
    rows of the kind (heart-rate samples, workouts), the part that tells them apart."""
    return ":".join((f"{DEMO_KEY_PREFIX}{kind}", key, *parts))
