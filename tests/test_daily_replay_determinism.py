"""Compare fresh builds, with byte and evidence checks on both methods.

Child and item ceilings in seconds. They are ceilings, not performance targets; the same table
is in tests/test_daily_determinism_site_map.py, whose plugin
(``-p test_daily_determinism_site_map``) sets the item marks.

| Work | Attempt | Lock wait | Reserve | Child total | Serial children | Pytest item |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite replay | 90 | 120 | 30 | 330 | 3 | 1080 |
| SQLite corruption with two cold fixtures | 90 | 120 | 30 | 330 | 2 | 1080 |
| Map observer (no inner pytest or replay child) | 100 | 140 | 30 | 370 | 2 | 840 |
| PostgreSQL replay including heap control | 140 | 200 | 60 | 540 | 4 | 2400 |
| Other focused tests, injected faults with scaled clocks | - | - | - | - | 0 | 60 |

Child total = twice the attempt + lock wait allowance + reserve. Only a first child execution
timeout is retried, once, exclusively after the active peers drain.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections import defaultdict
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import product
from math import inf, nextafter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
import time_machine
from sqlalchemy import Text, cast, delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.daily_replay_archive import (
    HRV,
    NORMAL_BATCH,
    OXYGEN,
    REST,
    SNAPSHOT,
    Archive,
    RankMap,
    Replay,
    apple_step_revisions,
    at,
    day,
    invented,
    load_archive,
    retained_history,
    settings,
    write_apple_history,
    write_sleep_choices,
)
from support.daily_validity_sleep import TAILS, scans
from support.sqlite_schema import schema_image
from test_daily_determinism_site_map import (
    PLUGIN,
    ChildInfrastructureError,
    _attempt,
    _run_uid,
    watched_child,
)

from app.core.timeutil import as_utc
from app.db.base import Base
from app.models.derived import DerivedDay
from app.models.health import Steps
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.interpretation import derived, google_daily_readers
from app.services.providers import (
    apple_archive,
    apple_normalize,
    apple_readers,
    apple_sleep,
    apple_steps,
    garmin_readers,
)
from app.services.readers import (
    ArchiveTrace,
    CalendarRead,
    DailyInputBudget,
    DailyInputLimit,
    DashboardSources,
    daily_window,
)

FIXTURES = ("single", "tail1", "tail2", "mixture")
CASES = [
    pytest.param(
        Replay(fixture, rank, load, batch), seed, id=f"{fixture}-{rank}-{load}-{seed}-{batch}"
    )
    for fixture, rank, load, seed, batch in product(
        FIXTURES, (False, True), (False, True), (1, 2), (1, NORMAL_BATCH)
    )
]
METRICS = ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")
ROOT = Path(__file__).resolve().parents[1]
ZONE = "UTC"


class ReplayMismatch(AssertionError):
    """Report the first differing bytes instead of printing full evidence documents."""


def wire(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def same(expected: object, actual: object, site: str) -> None:
    left, right = wire(expected), wire(actual)
    if left == right:
        return
    offset = next(
        (i for i, (a, b) in enumerate(zip(left, right, strict=False)) if a != b),
        min(len(left), len(right)),
    )
    start = max(0, offset - 30)
    raise ReplayMismatch(
        f"{site}, byte {offset}: {left[start : offset + 35]!r} != {right[start : offset + 35]!r}"
    )


def without_links(row: dict) -> dict:
    """The twelve paths of the retained-day contract, at their exact positions."""
    content = deepcopy(row)
    content.pop("_scoped_input_members", None)  # D01
    for metric in METRICS:
        evidence = content["selected"][metric]["evidence"]
        evidence.pop("ids")  # D02
        evidence.pop("digest")  # D03
    for session in content["sleep"]["sessions"]:
        session["evidence"].pop("ids")  # D04
        session["evidence"].pop("digest")  # D05
        session.pop("session_id")  # D06
    for stream in content["streams"]:
        for obs in stream["observations"]:
            if stream["provider"] != "GOOGLE":  # D07–D09 are written on direct streams only.
                obs.pop("evidence_members")
                obs["evidence"].pop("ids")
                obs["evidence"].pop("digest")
            obs.pop("evidence_id", None)  # D10
            obs.pop("record")  # D11
    for stream in content["manual_profile"]:
        for obs in stream["observations"]:
            obs.pop("record")  # D12
    return content


def _digest(domain: str, data: object) -> str:
    return sha256(wire([domain, 1, data])).hexdigest()


def _summary(members: list[str]) -> dict:
    ordered = sorted(set(members))
    return dict(
        ids=ordered[:64],
        count=len(ordered),
        digest=_digest("set", ordered),
        complete=len(ordered) <= 64,
    )


def _instant(value: datetime) -> str:
    # A naive value would be read in the machine's own zone by astimezone: a database read
    # labels it first (as_utc, as the product does), so this never guesses.
    if value.tzinfo is None:
        raise TypeError(f"naive datetime {value!r}: label it where it is read (as_utc)")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _stage_reference(row: dict, identifier: UUID) -> str:
    tag = ["apple", "sleep", str(identifier)]
    stage = row["source_record_id"].rsplit(":", 1)[1]
    times = [_instant(row["start_time"]), _instant(row["end_time"])]
    revision = _digest("projection", [*tag, [["stage", stage]], times])
    return ".".join(["projection", *tag, revision])


@dataclass
class Links:
    references: dict[str, str]
    identifiers: dict[tuple[str, str], str]
    google_records: dict[str, str]
    owners: dict[str, str]
    membership: dict[date, Membership]


def fixture_links(archive: Archive, history: dict, actual: RankMap, common: RankMap) -> Links:
    links = Links({}, {}, {}, {}, _fixture_membership(archive, history, actual))
    for archive_name, table, key_index, hash_index in (
        ("google", "raw_health_data", 2, 4),
        ("apple", "apple_raw_records", 3, 5),
        ("garmin", "garmin_raw_records", 2, 4),
    ):
        for row in history[table]:
            identifier = str(row[0])
            ref = f"raw.{archive_name}.{identifier}.{row[hash_index]}"
            links.references[ref] = ref
            links.identifiers[table, identifier] = identifier
            if archive_name == "google":
                links.google_records[ref] = row[key_index]
    for key, identifier in actual.items():
        links.identifiers[key[0], str(identifier)] = str(common[key])
    for record in archive.apple:
        prepared, _ = apple_normalize.prepare_record(record)
        for model, row in prepared:
            key = model.__tablename__, "APPLE", row["google_data_point_id"]
            if key[0] == "sleep_sessions" and row["source_record_id"].endswith((":core", ":deep")):
                ref = _stage_reference(row, actual[key])
                links.references[ref] = _stage_reference(row, common[key])
                links.owners[ref] = record.source_name or ""
    if len(archive.days) > 1:
        for i in (3001, 3002):
            manual = str(UUID(int=i))
            links.identifiers["manual_measurements", manual] = manual
    return links


_METRIC_TABLE: dict[str, str] = dict(
    zip(
        METRICS,
        (
            "steps",
            "sleep_sessions",
            "resting_heart_rate",
            "heart_rate_variability",
            "oxygen_saturation",
        ),
        strict=True,
    )
)


ObservationSpan = tuple[str, str]
SessionSpan = tuple[str, str, str, str]


@dataclass
class Membership:
    charges: dict[tuple[str, str], list[str]]
    google: dict[tuple[str, str, ObservationSpan], list[tuple[str, str]]]
    direct: dict[tuple[str, str], list[str]]
    sessions: dict[SessionSpan, dict[str, list[str]]]

    def charge(self, table: str, identifier: object, scope: str | None = None) -> None:
        key = table, str(identifier)
        assert key not in self.charges
        self.charges[key] = [scope] if scope else []


def _fixture_google(archive: Archive, refs: dict, days: dict) -> None:
    kinds = {
        "steps": ("steps", "steps"),
        "sleep": ("sleep_seconds", "sleep"),
        REST: ("resting_bpm", "dailyRestingHeartRate"),
        HRV: ("hrv_ms", "dailyHeartRateVariability"),
        OXYGEN: ("spo2", "dailyOxygenSaturation"),
    }
    names = sorted(body["name"] for bodies in archive.google.values() for body in bodies)
    for kind, bodies in archive.google.items():
        metric, field = kinds[kind]
        for body in bodies:
            point = body[field]
            if kind in ("sleep", "steps"):
                start, end = (
                    datetime.fromisoformat(point["interval"][field])
                    for field in ("startTime", "endTime")
                )
                offsets = [
                    d
                    for d in archive.days
                    if (end.date() == d if kind == "sleep" else start.date() <= d <= end.date())
                ]
            else:
                offsets = [date.fromisoformat(point["date"])]
                start = end = datetime.combine(offsets[0], datetime.min.time(), UTC)
            span = _instant(start), _instant(end)
            for civil in offsets:
                identifier = str(UUID(int=2000 + names.index(body["name"])))
                members = days[civil]
                members.charge("raw_health_data", identifier, f"google.{metric}")
                platform = body["dataSource"]["platform"]
                ref = refs["google", identifier]
                members.google[metric, platform, span].append((body["name"], ref))
                if kind == "sleep" and point["summary"]["minutesAsleep"] >= 0:
                    groups = members.sessions.setdefault(("GOOGLE", platform, *span), {})
                    assert body["name"] not in groups
                    groups[body["name"]] = [ref]


# Google kinds: (metric, definition, payload field, value field or None for sleep).
_GOOGLE_KINDS = {
    "steps": ("steps", "interval_count_prorated", "steps", "count"),
    "sleep": ("sleep_seconds", "session_asleep_estimate", "sleep", None),
    REST: ("resting_bpm", "daily_resting", "dailyRestingHeartRate", "beatsPerMinute"),
    HRV: ("hrv_ms", "daily_rmssd", "dailyHeartRateVariability", "rmssd"),
    OXYGEN: ("spo2", "daily_average", "dailyOxygenSaturation", "averagePercentage"),
}
_ABSENT = "absent"


def _google_value(kind: str, point: dict, start: datetime, end: datetime, civil: date):
    """The fixture's own arithmetic for one Google observation on one civil day."""
    _, _, _, field = _GOOGLE_KINDS[kind]
    if kind == "steps":
        count = point["count"]
        first = datetime.combine(civil, datetime.min.time(), UTC)
        left, right = max(start, first), min(end, first + timedelta(days=1))
        included = (right - left) // timedelta(microseconds=1)
        duration = (end - start) // timedelta(microseconds=1)
        return None if count < 0 else float(Fraction(count) * included / duration)
    if kind == "sleep":
        minutes = point["summary"]["minutesAsleep"]
        elapsed = Fraction((end - start) // timedelta(microseconds=1), 1_000_000)
        return None if minutes < 0 else float(min(Fraction(minutes) * 60, elapsed))
    value = point[field]
    return None if value <= 0 else float(value)


def google_tuples(archive: Archive, history: dict) -> dict:
    """date → (metric, platform, definition) → ordered observation tuples (start, end,
    source start, source end, record, raw ID, value). Interval spans are the whole source
    interval on every day it touches; a civil summary has no start/end and midnight source
    endpoints. Raw IDs are the archive writer's fixed IDs, checked against the history."""
    names = sorted(body["name"] for bodies in archive.google.values() for body in bodies)
    retained = {row[0]: row for row in history["raw_health_data"]}
    days: dict = defaultdict(lambda: defaultdict(list))
    for kind, bodies in archive.google.items():
        metric, definition, payload, _ = _GOOGLE_KINDS[kind]
        for body in bodies:
            identifier = 2000 + names.index(body["name"])
            row = retained[str(UUID(int=identifier))]
            assert (row[1], row[2]) == (kind, body["name"]), (row[:3], kind, body["name"])
            point = body[payload]
            if kind in ("steps", "sleep"):
                start, end = (
                    datetime.fromisoformat(point["interval"][name])
                    for name in ("startTime", "endTime")
                )
                if kind == "sleep":
                    civils = [end.date()]
                else:
                    civils = [d for d in archive.days if start.date() <= d <= end.date()]
                spans = [_instant(start), _instant(end)] * 2
            else:
                start = end = datetime.combine(
                    date.fromisoformat(point["date"]), datetime.min.time(), UTC
                )
                civils = [start.date()]
                spans = [_ABSENT, _ABSENT, _instant(start), _instant(start)]
            platform = body["dataSource"]["platform"]
            for civil in civils:
                if civil not in archive.days:
                    continue
                value = _google_value(kind, point, start, end, civil)
                days[civil][metric, platform, definition].append(
                    [*spans, body["name"], identifier, value]
                )
    for streams in days.values():
        for observations in streams.values():
            observations.sort(key=lambda item: (item[2], item[4]))
    return days


def _observed_google_tuples(row: dict, *, evidence: bool) -> dict:
    observed = {}
    for stream in row["streams"]:
        if stream.get("provider", "GOOGLE") != "GOOGLE":
            continue
        key = stream["metric"], stream["source_metadata"]["platform"], stream["definition"]
        assert key not in observed, key
        items = []
        for obs in stream["observations"]:
            spans = [
                _ABSENT
                if name not in obs
                else None
                if obs[name] is None
                else _instant(datetime.fromisoformat(obs[name]))
                for name in ("start", "end", "source_start", "source_end")
            ]
            raw = _ABSENT
            if evidence:
                matches = [i for i in range(2000, 2100) if str(UUID(int=i)) in obs["evidence_id"]]
                assert len(matches) == 1, obs["evidence_id"]
                raw = matches[0]
            else:
                assert "evidence_id" not in obs
            items.append([*spans, obs["record"], raw, obs["value"]])
        observed[key] = items
    return observed


def check_google_tuples(row: dict, expected: dict, *, evidence: bool) -> None:
    day_value = date.fromisoformat(row["date"])
    wanted = {
        key: [item if evidence else [*item[:5], _ABSENT, item[6]] for item in items]
        for key, items in expected.get(day_value, {}).items()
    }
    same(
        {"|".join(key): items for key, items in sorted(wanted.items())},
        {
            "|".join(key): items
            for key, items in sorted(_observed_google_tuples(row, evidence=evidence).items())
        },
        f"{row['date']} Google observation tuples",
    )


def _fixture_garmin(archive: Archive, refs: dict, ranks: RankMap, days: dict) -> None:
    kinds = {
        "steps": ("steps", "steps"),
        "daily-summaries": ("resting_bpm", "resting-heart-rate"),
        "hrv-summaries": ("hrv_ms", "hrv"),
        "spo2": ("spo2", "spo2"),
        "sleep": ("sleep_seconds", "sleep"),
    }
    pages = [(kind, body) for kind, bodies in archive.garmin.items() for body in bodies]
    for identifier, (kind, body) in enumerate(pages, 1):
        metric, binding = kinds[kind]
        civil = date.fromisoformat(body["calendarDate"])
        table = _METRIC_TABLE[metric]
        [projection] = [
            value
            for (name, provider, key), value in ranks.items()
            if (name, provider) == (table, "GARMIN")
            and key.startswith(f"garmin:{binding}:{civil}:")
        ]
        members = days[civil]
        members.charge("garmin_raw_records", identifier, f"garmin.{metric}")
        members.charge(table, projection, f"garmin.{metric}")
        ref = refs["garmin", str(identifier)]
        members.direct[metric, "GARMIN"].append(ref)
        if kind == "sleep":
            span = tuple(
                _instant(datetime.fromtimestamp(body[field] / 1000, UTC))
                for field in ("sleepStartTimestampGMT", "sleepEndTimestampGMT")
            )
            members.sessions["GARMIN", "GARMIN", *span] = {str(civil): [ref]}


def _apple_charges(record, metric: str, first: datetime, stop: datetime) -> bool:
    start, end = record.start, record.end or record.start
    assert start is not None and end is not None
    if metric == "sleep_seconds":
        if "value" not in record.body["point"]:
            return first - timedelta(days=1) <= end < stop
        return end >= first - timedelta(days=1) and start < stop + timedelta(hours=1)
    if metric == "steps":
        if record.body.get("aggregation") == "days":
            return first - timedelta(days=2) <= start < stop + timedelta(days=2)
        return start < stop and end >= first
    return first <= start < stop


def _fixture_apple(archive: Archive, ranks: RankMap, days: dict) -> None:
    metrics = {
        "sleep_analysis": "sleep_seconds",
        "StepCount": "steps",
        "step_count": "steps",
        "RestingHeartRate": "resting_bpm",
        "HeartRateVariabilitySDNN": "hrv_ms",
        "OxygenSaturation": "spo2",
    }
    versions = defaultdict(list)
    for identifier, record in enumerate(archive.apple, 1):
        versions[record.channel, record.kind, record.key].append((identifier, record))
    apple_sessions = defaultdict(list)
    for (channel, kind, key), entries in versions.items():
        identifier, record = entries[-1]
        metric = metrics[record.type.removeprefix("HKQuantityTypeIdentifier")]
        table = _METRIC_TABLE[metric]
        [projection] = [
            value
            for (name, provider, point), value in ranks.items()
            if (name, provider, point) == (table, "APPLE", f"apple:{channel}:{kind}:{key}")
        ]
        start, end = record.start, record.end or record.start
        assert start is not None and end is not None
        ref = f"raw.apple.{identifier}.{record.digest}"
        if len(entries) > 1:
            stage = record.body["point"]["value"].lower()
            ref = _stage_reference(
                {"source_record_id": f":{stage}", "start_time": start, "end_time": end}, projection
            )
        for civil, members in days.items():
            first = datetime.combine(civil, datetime.min.time(), UTC)
            stop = first + timedelta(days=1)
            if _apple_charges(record, metric, first, stop):
                members.charge(table, projection, f"apple.{metric}")
                members.charge("apple_raw_records", identifier, f"apple.{metric}")
            if metric == "sleep_seconds":
                wake = day(5) if record.source_name == "Nap" else end.date()
                if civil == wake:
                    members.direct[metric, "APPLE"].append(ref)
                    apple_sessions[civil, record.source_name].append((start, end, ref))
            elif metric == "steps":
                if first <= start < stop or start < first < end:
                    members.direct[metric, "APPLE"].append(ref)
            elif civil == start.date() and not (civil == day(8) and metric == "hrv_ms"):
                members.direct[metric, "APPLE"].append(ref)

    for (civil, owner), parts in apple_sessions.items():
        first = _instant(min(part[0] for part in parts))
        last = _instant(max(part[1] for part in parts))
        groups = days[civil].sessions.setdefault(("APPLE", "HEALTH_KIT", first, last), {})
        groups[owner or ""] = [ref for _, _, ref in parts]


def _fixture_membership(archive: Archive, history: dict, ranks: RankMap) -> dict[date, Membership]:
    refs = {
        (provider, str(row[0])): f"raw.{provider}.{row[0]}.{row[hash_column]}"
        for provider, table, hash_column in (
            ("google", "raw_health_data", 4),
            ("garmin", "garmin_raw_records", 4),
        )
        for row in history[table]
    }
    days = {d: Membership({}, defaultdict(list), defaultdict(list), {}) for d in archive.days}
    _fixture_google(archive, refs, days)
    _fixture_garmin(archive, refs, ranks, days)
    _fixture_apple(archive, ranks, days)
    if len(days) > 1:
        for members in days.values():
            for i in (3001, 3002):
                members.charge("manual_measurements", UUID(int=i))
    return days


def _check_membership(row: dict, expected: Membership) -> None:
    charges = {
        (table, identifier): scopes for table, identifier, _, scopes in row["_scoped_input_members"]
    }
    assert len(charges) == len(row["_scoped_input_members"]), "duplicate fixture charge"
    assert charges == expected.charges, (
        f"{row['date']} fixture charge scope membership",
        [
            (key, charges.get(key), expected.charges.get(key))
            for key in sorted(charges.keys() | expected.charges.keys())
            if charges.get(key) != expected.charges.get(key)
        ][:5],
    )
    google, direct = defaultdict(list), {}
    for stream in row["streams"]:
        metric, provider = stream["metric"], stream["provider"]
        if provider == "GOOGLE":
            platform = stream["source_metadata"]["platform"]
            for obs in stream["observations"]:
                span = tuple(
                    _instant(datetime.fromisoformat(obs[field]))
                    for field in ("source_start", "source_end")
                )
                google[metric, platform, span].append((obs["record"], obs["evidence_id"]))
        else:
            assert (metric, provider) not in direct
            direct[metric, provider] = [obs["evidence_members"] for obs in stream["observations"]]
    # Identical civil-summary intervals share a span. The fixture's stable point keys
    # name their positions within that span, including the two rejected scalar inputs.
    observed = {
        (*key, position): pair
        for key, pairs in google.items()
        for position, pair in enumerate(pairs)
    }
    wanted = {
        (*key, position): pair
        for key, pairs in expected.google.items()
        for position, pair in enumerate(sorted(pairs))
    }
    assert observed == wanted, (
        f"{row['date']} fixture Google observation identity evidence",
        [key for key in observed.keys() | wanted.keys() if observed.get(key) != wanted.get(key)],
    )
    assert direct == {key: [sorted(refs)] for key, refs in expected.direct.items()}, (
        f"{row['date']} fixture direct observation membership",
        [
            key
            for key in direct.keys() | expected.direct.keys()
            if direct.get(key) != [sorted(expected.direct.get(key, []))]
        ],
    )

    manual = [
        [stream["metric"], obs["record"], obs["value"]]
        for stream in row["manual_profile"]
        for obs in stream["observations"]
    ]
    expected_manual = (
        [["weight", str(UUID(int=3001)), 70.0]]
        if ("manual_measurements", str(UUID(int=3001))) in expected.charges
        else []
    )
    same(expected_manual, manual, f"{row['date']} fixture manual observation membership")


def _session_identifier(row: dict, digest: str) -> str:
    source = row["selected"]
    return "s." + _digest(
        "session",
        [
            source["provider"],
            source["source"],
            row["start"],
            row["end"],
            digest,
            row["method_version"],
        ],
    )


def _session_key(session: dict) -> str:
    """The choice key, recomputed from the session's own interval: never read back."""
    source = session["selected"]
    identity = "\n".join(
        (
            source["provider"],
            source["source"],
            session["method_version"],
            session["start"],
            session["end"],
        )
    )
    return "sleep." + sha256(identity.encode()).hexdigest()[:32]


def _sleep_observation_owners(stream: dict, *, evidence: bool) -> list:
    """Ordered (interval, source interval, record, raw identity, value) of each observation."""
    owners = []
    for obs in stream["observations"]:
        span = [_instant(datetime.fromisoformat(obs[field])) for field in ("start", "end")]
        source = [
            _instant(datetime.fromisoformat(obs[field])) for field in ("source_start", "source_end")
        ]
        raw = None
        if evidence:
            [raw] = [i for i in (2016, 2017) if str(UUID(int=i)) in obs["evidence_id"]]
        owners.append([*span, *source, obs["record"], raw, obs["value"]])
    return owners


# The 8 Oct same-wake FITBIT pair: interval, source interval, record, raw ID, value.
_WAKE_TIE = [
    ["2026-10-08T01:00:00.000000Z", "2026-10-08T05:00:00.000000Z"] * 2
    + ["synthetic/sleep/wake-tie-1", 2016, 10800.0],
    ["2026-10-08T02:00:00.000000Z", "2026-10-08T05:00:00.000000Z"] * 2
    + ["synthetic/sleep/wake-tie-2", 2017, 7200.0],
]


def _stream_members(stream: dict, links: Links) -> list[str]:
    members = []
    for obs in stream["observations"]:
        if stream["provider"] != "GOOGLE":
            local = obs["evidence_members"]
            assert local == sorted(set(local))
            expected = _summary(local)
            same(expected, obs["evidence"], "D07–D09 direct observation evidence")
            sole = local[0] if len(local) == 1 else None
            assert obs["record"] == (sole or "evidence." + expected["digest"])
            assert obs["evidence_id"] == sole
            common = sorted(links.references[member] for member in local)
            refreshed = _summary(common)
            obs["evidence_members"] = common
            obs["evidence"] = refreshed
            obs["evidence_id"] = common[0] if sole else None
            obs["record"] = common[0] if sole else "evidence." + refreshed["digest"]
            members.extend(local)
        elif ref := obs["evidence_id"]:
            assert obs["record"] == links.google_records[ref]
            obs["evidence_id"] = links.references[ref]
            members.append(ref)
        else:
            assert obs["record"] in links.google_records.values()
    return sorted(set(members))


def _selected_members(row: dict, links: Links) -> dict[str, list[str]]:
    candidates = {}
    for stream in row["streams"]:
        members = _stream_members(stream, links)
        meta = stream["source_metadata"]
        source = meta["platform"] if stream["provider"] == "GOOGLE" else stream["source"]
        candidate = stream["metric"], stream["provider"], source
        assert candidate not in candidates
        candidates[candidate] = members
    winners = {}
    for metric in METRICS:
        cell = row["selected"][metric]
        selected = cell["selected"]
        local = (
            [] if selected is None else candidates[metric, selected["provider"], selected["source"]]
        )
        same(_summary(local), cell["evidence"], f"D02–D03 {metric} evidence")
        cell["evidence"] = _summary([links.references[member] for member in local])
        winners[metric] = local
    return winners


def _map_sessions(row: dict, links: Links, winner_members: list[str], expected: Membership) -> None:
    selection = row["selected"]["sleep_seconds"]["selected"]
    listed = row["sleep"]["state"] == "listed"
    wanted = {}
    if listed:
        assert selection is not None
        for span, groups in expected.sessions.items():
            if span[:2] != (selection["provider"], selection["source"]):
                continue
            if len(groups) == 1:
                wanted[span, None] = sorted(next(iter(groups.values())))
            else:
                # The two equal-bound Apple fixture owners have distinct expected roles.
                assert groups.keys() == {"Alpha", "Beta"}
                wanted[span, "main"] = sorted(groups["Alpha"])
                wanted[span, "additional"] = sorted(groups["Beta"])
    observed = {}
    for session in row["sleep"]["sessions"]:
        evidence = session["evidence"]
        source = session["selected"]
        span = source["provider"], source["source"], session["start"], session["end"]
        identity = span, None if (span, None) in wanted else session["role"]
        assert identity in wanted and identity not in observed, (
            f"{row['date']} fixture session identity evidence",
            identity,
        )
        expected_ids = wanted[identity]
        local = evidence["ids"] if evidence["complete"] else expected_ids
        same(_summary(local), evidence, "D04–D05 session evidence")
        observed[identity] = local
        assert local == expected_ids, (f"{row['date']} fixture session identity evidence", identity)
        same(
            _session_identifier(session, evidence["digest"]),
            session["session_id"],
            "D06 session ID",
        )
        same(_session_key(session), session["key"], f"{row['date']} session key")
        evidence = _summary([links.references[member] for member in local])
        session["evidence"] = evidence
        session["session_id"] = _session_identifier(session, evidence["digest"])
    assert observed == wanted, f"{row['date']} fixture session identity evidence"
    mains = [item["key"] for item in row["sleep"]["sessions"] if item["role"] == "main"]
    same(mains[0] if mains else None, row["sleep"]["main_session_key"], f"{row['date']} main key")
    if listed:
        assert sorted(ref for refs in observed.values() for ref in refs) == winner_members


def _map_index(row: dict, links: Links) -> None:
    index = row["_scoped_input_members"]
    assert index == sorted(index) and len({(entry[0], entry[1]) for entry in index}) == len(index)
    assert row["input_rows"] == len(index)
    assert row["input_bytes"] == sum(entry[2] for entry in index)
    common = []
    for table, identifier, size, scopes in index:
        assert size > 0
        assert scopes == sorted(set(scopes))
        assert all(scope.split(".", 1)[1] in (*METRICS, "weight", "height") for scope in scopes)
        common.append([table, links.identifiers[table, identifier], size, scopes])
    row["_scoped_input_members"] = sorted(common)


def map_links(result: dict, links: Links) -> dict:
    row = deepcopy(result)
    expected = links.membership[date.fromisoformat(row["date"])]
    winners = _selected_members(row, links)
    _map_sessions(row, links, winners["sleep_seconds"], expected)
    _map_index(row, links)
    for stream in row["manual_profile"]:
        for obs in stream["observations"]:
            assert obs["record"] == str(UUID(int=3001))
            obs["record"] = links.identifiers["manual_measurements", obs["record"]]
    return row


@dataclass(frozen=True)
class Read:
    archive: Archive
    context: Any
    methods: tuple[str, str]


def _read(archive: Archive) -> Read:
    # Re-resolved at the end of the previous stage: selected_build_context(settings) and the
    # selected method name (derived.SELECTED_METHOD, "source-daily/13") are where the
    # selected cards are still built (derived.build_range / derived_range, not the Umay
    # daily transfer or derived's item cursor). Final.
    context = selected_build_context(settings())
    selected = f"{derived.SELECTED_METHOD}:{context.selection_key}"
    return Read(archive, context, (derived.METHOD, selected))


async def _rows(sessions) -> list:
    async with sessions() as session:
        return list(
            (
                await session.scalars(
                    select(DerivedDay).order_by(DerivedDay.day, DerivedDay.method)
                )
            ).all()
        )


async def _cold(sessions, request: Read) -> None:
    first, last = request.archive.days[0], request.archive.days[-1]
    async with sessions.begin() as session:
        await session.execute(delete(DerivedDay))  # derived cache only
        for context in (None, request.context):
            await derived.register_range(session, first, last, ZONE, context=context)
    rows = await _rows(sessions)
    assert len(rows) == 2 * len(request.archive.days)
    assert all(
        (r.revision, r.built_revision, r.build_count, r.result) == (1, 0, 0, None) for r in rows
    )


async def _derived_image(sessions, request: Read, *, wide: bool) -> dict:
    await _cold(sessions, request)
    days = request.archive.days
    public = {}
    prepared_days = set()
    original_prepare = request.context.prepare
    assert original_prepare is not None

    async def prepare(session, requested, timezone):
        prepared = await original_prepare(session, requested, timezone)
        prepared_days.update(prepared)
        return prepared

    configured = replace(request.context, prepare=prepare)
    for context, method in zip((None, configured), request.methods, strict=True):
        if wide:
            assert await derived.build_range(
                sessions,
                days[0],
                days[-1],
                ZONE,
                context=context,
                account_inputs=context is not None,
            ) == len(days)
        else:
            for day_value in days:
                async with sessions.begin() as session:
                    fresh = await derived.rebuild_day(session, day_value, ZONE, context=context)
                    assert fresh["state"] == "current", fresh
        assert await derived.build_range(sessions, days[0], days[-1], ZONE, context=context) == 0
        async with sessions.begin() as session:
            dump = await derived.derived_range(session, days[0], days[-1], ZONE, context=context)
            for day_value, full in zip(days, dump["days"], strict=True):
                narrow = await derived.derived_range(
                    session, day_value, day_value, ZONE, context=context
                )
                same([full], narrow["days"], f"{day_value} {method} narrow versus wide read")
                assert full["state"] == "current" and full["revision"] == 1, full
            public[method] = dump
    assert prepared_days == (set(days) if wide and len(days) > 1 else set())
    rows = await _rows(sessions)
    keys = [(r.day.isoformat(), r.timezone, r.method) for r in rows]
    assert keys == sorted((str(d), ZONE, m) for d in days for m in request.methods)
    assert all((r.revision, r.built_revision, r.build_count) == (1, 1, 1) for r in rows)
    persisted = {
        method: [r.result for r in rows if r.method == method] for method in request.methods
    }
    selected = request.methods[1]
    _check_public_selected(public[selected], persisted[selected], "local selected cache")
    return {
        "keys_and_counts": [
            [*key, r.revision, r.built_revision, r.build_count]
            for key, r in zip(keys, rows, strict=True)
        ],
        "public": public,
        "persisted": persisted,
    }


_NORMALIZED_CHARGES = {
    "heart_rate_variability": ("hrv_ms", ("timestamp", "metrics"), ("source_record_id", "rmssd")),
    "oxygen_saturation": ("spo2", ("timestamp", "spo2"), ("source_record_id", "spo2")),
    "resting_heart_rate": ("resting_bpm", ("timestamp", "bpm"), ("source_record_id", "bpm")),
    "sleep_sessions": (
        "sleep_seconds",
        ("start_time", "end_time", "source_record_id", "device", "duration_seconds"),
        ("start_time", "end_time", "duration_seconds", "awake_seconds"),
    ),
    "steps": (
        "steps",
        ("start_time", "end_time", "count", "source_record_id", "device", "source_timezone"),
        ("source_record_id", "count"),
    ),
}
_ARCHIVE_CHARGES = {
    "raw_health_data": ("raw_json",),
    "apple_raw_records": ("body",),
    "garmin_raw_records": ("body",),
    "manual_measurements": ("value", "measured_at"),
}


async def _charge_rows(session, name: str, fields: tuple[str, ...], provider: str | None = None):
    table = Base.metadata.tables[name]
    columns = [cast(table.c[field], Text) for field in ("id", *fields)]
    query = select(table.c.id, *columns)
    if provider is not None:
        query = query.where(table.c.provider == provider)
    return {
        (name, str(identifier)): sum(len(part.encode()) for part in parts if part is not None)
        for identifier, *parts in await session.execute(query)
    }


async def _expected_charges(sessions) -> dict[tuple[str, str], int]:
    sizes = {}
    async with sessions() as session:
        for name, columns in _ARCHIVE_CHARGES.items():
            sizes.update(await _charge_rows(session, name, columns))
        for name, (_, apple, garmin) in _NORMALIZED_CHARGES.items():
            sizes.update(await _charge_rows(session, name, apple, "APPLE"))
            sizes.update(await _charge_rows(session, name, garmin, "GARMIN"))
    return sizes


def _check_charges(rows: list[dict], sizes: dict, ranks: RankMap) -> None:
    providers = {
        (name, str(identifier)): provider for (name, provider, _), identifier in ranks.items()
    }
    for row in rows:
        index = row["_scoped_input_members"]
        for table, identifier, charge, scopes in index:
            key = table, identifier
            same(sizes[key], charge, f"{row['date']} {table} input byte charge")
            if table in _NORMALIZED_CHARGES:
                metric = _NORMALIZED_CHARGES[table][0]
                assert scopes == [f"{providers[key].lower()}.{metric}"]


async def _recovered_apple(sessions, selected: list[dict], request: Read) -> tuple[list, list[str]]:
    """The selected sleep view's Apple groups for every Apple-won day, as the view now gets
    them: the replay's own groups from its one paid fragment transfer, read through the
    sealed window (``scientific_range`` with the sleep choice inputs, ``answer
    ["apple_sleep"]``). Since E1's closing round no product path calls
    ``recover_apple_sleep``; this is where the decision it fed is taken now."""
    from app.services.interpretation.interpretation_series import (
        ScientificScope,
        SealedRead,
        scientific_range,
    )

    apple_days = [
        row
        for row in selected
        if row["selected"]["sleep_seconds"]["selected"]
        == {"provider": "APPLE", "source": "HEALTH_KIT"}
    ]
    dates = [date.fromisoformat(row["date"]) for row in selected]
    sealed = SealedRead()
    async with sessions() as session:
        answer = await scientific_range(
            session,
            min(dates),
            max(dates),
            ZONE,
            context=request.context,
            scope=ScientificScope(
                metrics=("sleep_seconds",), sleep_choice_inputs=True, sealed=sealed
            ),
        )
    # The sealed read's own verdict: a day whose cached selected sleep group differs from
    # the replay's independent roles is withdrawn.
    withdrawn = sorted(str(value) for value in dates if sealed.sleep_withdrawn(value))
    groups = answer["apple_sleep"]
    recovered = []
    for row in apple_days:
        observed = [
            [
                _instant(item.start),
                _instant(item.end),
                item.value,
                list(item.assumptions),
                _summary(list(item.evidence.ids)),
            ]
            for item in groups
            if item.end.date().isoformat() == row["date"]
        ]
        expected = [
            [item["start"], item["end"], item["value"], item["assumptions"], item["evidence"]]
            for item in row["sleep"]["sessions"]
        ]
        same(expected, observed, f"{row['date']} recovered Apple sessions")
        # The full contributor list, not the 64-witness prefix: the parent checks it against
        # the fixture's session members.
        full = [
            sorted(item.evidence.ids)
            for item in groups
            if item.end.date().isoformat() == row["date"]
        ]
        recovered.append(
            [row["date"], [[*item[:4], ids] for item, ids in zip(observed, full, strict=True)]]
        )
    return recovered, withdrawn


def recovered_members(recovered: list, links: Links) -> list:
    """Every recovered Apple session's full contributor list against the fixture's members
    for its span (owners of an equal span as a set of groups), then each witness mapped to
    its common-rank identifier so that ranks compare."""
    mapped = []
    for date_text, sessions in recovered:
        expected = links.membership[date.fromisoformat(date_text)].sessions
        by_span: dict[tuple, list] = defaultdict(list)
        for start, end, *_, ids in sessions:
            by_span["APPLE", "HEALTH_KIT", start, end].append(sorted(ids))
        for span, observed in by_span.items():
            same(
                sorted(sorted(group) for group in expected[span].values()),
                sorted(observed),
                f"{date_text} recovered Apple session contributors",
            )
        mapped.append(
            [
                date_text,
                [
                    [*item[:4], sorted(links.references[ref] for ref in item[4])]
                    for item in sessions
                ],
            ]
        )
    return mapped


# Apple step charts: (winning bucket channel, {hour: (channels present, value)}, undivided).
APPLE_CHARTS = {
    8: (None, {23: (["export"], 1.5)}, False),
    10: ("hae", {}, True),
    11: ("export", {8: (["hae"], None), 9: (["hae"], None), 11: (["export"], 0.3)}, False),
}


def _chart_tuples(target: date, winner, hours: dict) -> list:
    return [
        [str(target), "APPLE", winner, hour, *hours.get(hour, ([], None))] for hour in range(24)
    ]


async def _step_chart(sessions, fixture: str) -> None:
    if fixture != "mixture":
        return
    async with sessions() as session:
        for offset, (winner, hours, undivided) in APPLE_CHARTS.items():
            target, zone = day(offset), ZoneInfo(ZONE)
            trace = ArchiveTrace()
            seen: dict = {}
            winners = apple_steps._daily_bucket_winners

            def observe(terms, counts, daily, _winners=winners, _seen=seen):
                found = _winners(terms, counts, daily)
                for key, items in terms.items():
                    if items:
                        _seen.setdefault(("hour", key[1], key[2]), set()).add(key[0])
                for civil, (_, channel, _) in found.items():
                    _seen["winner", civil] = channel
                return found

            with patch.object(apple_steps, "_daily_bucket_winners", observe):
                _, chart = await apple_readers.daily_values(
                    session, daily_window(target, 1, zone), zone, ("steps",), trace=trace
                )
            assert chart is not None and len(chart) == 24, chart
            observed = [
                [
                    str(target),
                    "APPLE",
                    seen.get(("winner", target)),
                    hour,
                    sorted(seen.get(("hour", target, hour), ())),
                    chart[hour],
                ]
                for hour in range(24)
            ]
            same(_chart_tuples(target, winner, hours), observed, f"Apple step chart {target}")
            assert (target in trace.undivided_steps) == undivided


def _trace_day(trace: ArchiveTrace, day_value) -> dict:
    sleeps = {}
    for (date_key, source), items in trace.sleeps.items():
        if date_key == day_value:
            sleeps[source] = [
                asdict(item)
                | {
                    "start": _instant(item.start),
                    "end": _instant(item.end),
                    "exact_seconds": str(item.exact_seconds),
                    "fragments": [
                        [_instant(start), _instant(end), stage, ref]
                        for start, end, stage, ref in item.fragments
                    ],
                }
                for item in items
            ]
    return {
        "sleep_sessions": sleeps,
        "scalars": {
            f"{metric}.{source}": asdict(evidence)
            for (date_key, metric, source), evidence in trace.scalars.items()
            if date_key == day_value
        },
        "undivided_steps": day_value in trace.undivided_steps,
    }


async def _provider_trace(session, days, provider: str) -> list:
    zone = ZoneInfo(ZONE)
    window = daily_window(days[-1], len(days), zone)
    trace = ArchiveTrace()
    if provider == "GOOGLE":
        sources = DashboardSources(metrics=METRICS)
        reads = await google_daily_readers.daily_values(
            session, window, days[-1], zone, sources, trace
        )
        # Read order is kept; each value is paired with its own source, metric, date and
        # trace evidence.
        values = {
            d: [
                [
                    str(d),
                    metric,
                    value.source,
                    asdict(value),
                    asdict(evidence)
                    if (evidence := trace.scalars.get((d, metric, value.source)))
                    else None,
                ]
                for read in reads
                if d in read.days
                for metric, value in read.days[d].items()
            ]
            for d in days
        }
    elif provider == "APPLE":
        values, _ = await apple_readers.daily_values(session, window, zone, METRICS, trace=trace)
    else:
        reading = garmin_readers.DailyReading(METRICS, provider, trace)
        values = await garmin_readers.read_daily_values(session, days[0], days[-1], zone, reading)
    return [[str(d), values.get(d), _trace_day(trace, d)] for d in days]


def check_google_pairing(entries: list, archive: Archive) -> None:
    """Every paired Google evidence ID names a fixture record of the value's own platform
    and metric."""
    kinds = {kind: metric for kind, (metric, *_) in _GOOGLE_KINDS.items()}
    names = sorted(body["name"] for bodies in archive.google.values() for body in bodies)
    owners = {
        str(UUID(int=2000 + names.index(body["name"]))): (
            kinds[kind],
            body["dataSource"]["platform"],
        )
        for kind, bodies in archive.google.items()
        for body in bodies
    }
    for day_text, metric, source, value, evidence in entries:
        assert value["source"] == source, (day_text, metric, value)
        if evidence is None:
            continue
        for ref in evidence["ids"]:
            [owner] = [key for key in owners if key in ref]
            same(
                [metric, source], list(owners[owner]), f"{day_text} {metric} read and trace pairing"
            )


async def _check_provider_width(sessions, archive: Archive) -> None:
    async with sessions() as session:
        for provider in ("GOOGLE", "APPLE", "GARMIN"):
            singles = {
                date_key: (await _provider_trace(session, (date_key,), provider))[0]
                for date_key in archive.days
            }
            if provider == "GOOGLE":
                for single in singles.values():
                    check_google_pairing(single[1] or [], archive)
            # The smaller read starts inside the Apple nap and ends inside a step interval.
            for days in (archive.days, archive.days[5:9]):
                same(
                    [singles[date_key] for date_key in days],
                    await _provider_trace(session, days, provider),
                    f"{provider} multi-day provider trace {days[0]} through {days[-1]}",
                )


# The 10 Oct Band2 untimed day buckets in their input order (hour, count): HAE "days" points.
BAND2_STEPS = ((2, "0.281"), (1, "0.171"), (0, "0.048"))


async def _step_fold_order(sessions) -> None:
    """Full contributor tuples of the Band2 day buckets on the untraced and the traced route:
    channel, device, interval, exact count, daily and interval flags, and on the traced
    route each origin resolved to its archived point."""
    from app.models.apple import AppleRawRecord

    zone = ZoneInfo(ZONE)
    original = apple_steps._daily_step
    images = {}
    for traced in (False, True):
        seen: list = []

        def visit(step, window, covered, sweep, origins, _seen=seen):
            if step.start.date() == day(10):
                _seen.append(
                    [
                        step.channel,
                        list(step.device),
                        _instant(step.start),
                        _instant(step.end),
                        str(step.count),
                        step.daily,
                        step.has_interval,
                        list(origins),
                    ]
                )
            return original(step, window, covered, sweep, origins)

        async with sessions() as session:
            with patch.object(apple_steps, "_daily_step", visit):
                totals, _ = await apple_steps.step_days(
                    session,
                    daily_window(day(10), 1, zone),
                    zone,
                    trace=ArchiveTrace() if traced else None,
                )
            bodies = {
                f"raw.apple.{identifier}.{sha}": body
                for identifier, sha, body in await session.execute(
                    select(AppleRawRecord.id, AppleRawRecord.body_sha256, AppleRawRecord.body)
                )
            }
        for entry in seen:
            entry[-1] = [
                [
                    bodies[ref]["point"]["source"],
                    bodies[ref]["point"]["date"],
                    bodies[ref]["point"]["qty"],
                    bodies[ref]["aggregation"],
                ]
                for ref in entry[-1]
            ]
        images[traced] = seen
        same(0.0, totals[day(10)], "site 17 exact undivided step fold")
    for traced, seen in images.items():
        same(
            [
                [
                    "hae",
                    ["Band2", None],
                    _instant(at(10, hour)),
                    _instant(at(10, hour)),
                    str(Fraction(count)),
                    True,
                    False,
                    [["Band2", at(10, hour).isoformat(), float(count), "days"]] if traced else [],
                ]
                for hour, count in BAND2_STEPS
            ],
            seen,
            f"site 17 Band2 contributors, {'traced' if traced else 'untraced'} route",
        )


@asynccontextmanager
async def _sqlite_sessions():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.connect() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            assert raw is not None
            await raw._execute(raw._conn.deserialize, schema_image())
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _sqlite_scan(sessions, alternate: bool) -> dict:
    suffix = "DESC" if alternate else "ASC"
    async with sessions.begin() as session:
        await scans(session, alternate)
        await session.execute(text("DROP INDEX IF EXISTS replay_wake"))
        await session.execute(
            text(
                "CREATE INDEX replay_wake ON raw_health_data "
                f"(data_type,source_end_time,source_start_time {suffix},id {suffix})"
            )
        )
        wake = (
            "SELECT google_data_point_id FROM raw_health_data INDEXED BY replay_wake "
            "WHERE data_type = 'sleep' ORDER BY source_end_time"
        )
        heap = (
            "SELECT google_data_point_id FROM sleep_sessions NOT INDEXED WHERE provider = 'APPLE'"
        )
        plan = list(await session.execute(text("EXPLAIN QUERY PLAN " + wake)))
        assert any("replay_wake" in row[3] for row in plan)
        return {
            "wake": list(await session.scalars(text(wake))),
            "heap": list(await session.scalars(text(heap))),
        }


async def _postgres_scan(sessions, alternate: bool) -> dict:
    suffix = "DESC" if alternate else "ASC"
    async with sessions.begin() as session:
        await session.execute(text("DROP INDEX IF EXISTS replay_wake"))
        await session.execute(
            text(
                "CREATE INDEX replay_wake ON raw_health_data "
                f"(data_type,source_end_time,source_start_time {suffix},id {suffix}) "
                "INCLUDE (google_data_point_id)"
            )
        )
        await session.execute(text("ANALYZE raw_health_data"))
        # Isolate the suffix from the planner toggle. The probe prescribes wake time
        # only; the two equal-wake rows may legitimately follow either index suffix.
        wake = (
            "SELECT google_data_point_id FROM raw_health_data "
            "WHERE data_type = 'sleep' ORDER BY source_end_time"
        )
        await _postgres_plan(session, sequential=False)
        index_plan = list(await session.scalars(text("EXPLAIN (COSTS OFF) " + wake)))
        assert any("replay_wake" in line for line in index_plan), index_plan
        indexed = list(await session.scalars(text(wake)))
        await _postgres_plan(session, sequential=alternate)
        plan = list(await session.scalars(text("EXPLAIN (COSTS OFF) " + wake)))
        assert any(("Seq Scan" if alternate else "replay_wake") in line for line in plan), plan
        zone = ZoneInfo(ZONE)
        reader = google_daily_readers._sleep_query(
            daily_window(day(1), 1, zone),
            DashboardSources(),
            traced=True,
            session=session,
        )
        sql = str(
            reader.compile(
                dialect=session.get_bind().dialect, compile_kwargs={"literal_binds": True}
            )
        )
        reader_plan = list(await session.scalars(text("EXPLAIN (COSTS OFF) " + sql)))
        raw_plan = [line for line in reader_plan if "on raw_health_data raw_health_data_1" in line]
        assert raw_plan, reader_plan
        assert any(("Seq Scan" if alternate else "Index") in line for line in raw_plan), reader_plan
        apple_heap = {}
        for table_name in _METRIC_TABLE.values():
            table = Base.metadata.tables[table_name]
            apple_heap[table_name] = list(
                await session.scalars(
                    select(table.c.google_data_point_id)
                    .where(table.c.provider == "APPLE")
                    .order_by(text("ctid"))
                )
            )
        return {
            "wake": indexed,
            "heap": apple_heap,
            "plan": plan,
            "reader_plan": reader_plan,
            "backend": await session.scalar(text("SELECT pg_backend_pid()")),
            # The server that answered, as the server itself reports it: matched in the
            # report against the start time read inside the lane's own container.
            "server": await session.scalar(text("SELECT pg_postmaster_start_time()::text")),
            "garmin_heap": list(
                await session.scalars(text("SELECT id FROM garmin_raw_records ORDER BY ctid"))
            ),
        }


async def _postgres_plan(session, *, sequential: bool) -> None:
    for setting, active in (
        ("enable_seqscan", sequential),
        ("enable_indexscan", not sequential),
        ("enable_indexonlyscan", not sequential),
        ("enable_bitmapscan", False),
    ):
        expected = "on" if active else "off"
        await session.execute(text(f"SET {setting} = {expected}"))
        assert await session.scalar(text(f"SHOW {setting}")) == expected


def _choice_state(row: dict) -> list:
    sleep = row["sleep"]
    return [
        sleep["state"],
        sleep["main_by"],
        sleep["choice_stale"],
        [item["role"] for item in sleep["sessions"]],
    ]


async def _prior_choice_states(sessions, request: Read) -> None:
    for offset, roles in ((5, ["additional", "main"]), (6, ["main", "additional"])):
        async with sessions.begin() as session:
            item = await derived.rebuild_day(session, day(offset), ZONE, context=request.context)
        same(
            ["listed", "rule", False, roles],
            _choice_state(item["result"]),
            f"day {offset} state before the stored choice",
        )


async def _exercise(sessions, options: Replay, *, postgres: bool) -> dict:
    archive = invented(options.fixture)
    request = _read(archive)
    with time_machine.travel(SNAPSHOT, tick=False):
        actual = await load_archive(sessions, archive, options, choices=False)
        if options.fixture == "mixture":
            await _prior_choice_states(sessions, request)
            await write_sleep_choices(sessions)
        history = await retained_history(sessions)
        common = {key: UUID(int=i) for i, key in enumerate(sorted(actual), 1)}
        links = fixture_links(archive, history, actual, common)
        sizes = await _expected_charges(sessions)
        images, scans = [], []
        for alternate in (False, True):
            scans.append(await (_postgres_scan if postgres else _sqlite_scan)(sessions, alternate))
            if options.fixture == "mixture":
                await _step_fold_order(sessions)
                await _check_provider_width(sessions, archive)
            wide = await _derived_image(sessions, request, wide=True)
            fresh = await _derived_image(sessions, request, wide=False)
            selected = fresh["persisted"][request.methods[1]]
            await _step_chart(sessions, options.fixture)
            _check_charges(wide["persisted"][request.methods[1]], sizes, actual)
            _check_charges(selected, sizes, actual)
            recovered, withdrawn = await _recovered_apple(sessions, selected, request)
            images.append(
                {"wide": wide, "fresh": fresh, "recovered": recovered, "withdrawn": withdrawn}
            )
        same(history, await retained_history(sessions), "archive history after both methods")
    return {
        "scans": scans,
        "history": history,
        "images": images,
        "methods": request.methods,
        "rank": [[*key, str(identifier)] for key, identifier in actual.items()],
        "owners": links.owners,
        "hash": hash("daily replay seed"),
        "tzdata": _tzdata_version(),
        "options": asdict(options),
        "seed": os.environ.get("PYTHONHASHSEED"),
    }


def _tzdata_version() -> str:
    import tzdata

    return tzdata.__version__


async def _child(options: Replay, template: str | None, clone: str | None = None) -> dict:
    if template:
        from support import pg_backend

        assert clone is not None and clone.startswith("healthos_it_") and len(clone) == 24
        pg_backend._template = template
        # The parent owns this attempt's clone name: bind only pg_backend's name factory.
        owned = SimpleNamespace(
            uuid4=lambda: SimpleNamespace(hex=clone.removeprefix("healthos_it_") + "0" * 20)
        )
        with patch.object(pg_backend, "uuid", owned):
            async with pg_backend.postgres_sessions() as sessions:
                async with sessions.kw["bind"].connect() as connection:
                    current = await connection.scalar(text("SELECT current_database()"))
                    await connection.commit()  # end the check's own transaction before the replay
                    assert current == clone, (current, clone)
                    pinned = async_sessionmaker(connection, expire_on_commit=False)
                    return await _exercise(pinned, options, postgres=True) | {"clone": current}
    from support.sqlite_database import install

    install()  # this process has no tests/conftest.py to install the SQLite dialect
    async with _sqlite_sessions() as sessions:
        return await _exercise(sessions, options, postgres=False) | {"clone": None}


def _clone_admin():
    """The disposable server's admin: does one named clone exist, drop one named clone."""
    from support import pg_backend

    def exists(name: str) -> bool:
        admin = pg_backend._admin()
        try:
            with admin.connect() as connection:
                query = text("SELECT 1 FROM pg_database WHERE datname = :name")
                return connection.scalar(query, {"name": name}) is not None
        finally:
            admin.dispose()

    def drop(name: str) -> None:
        admin = pg_backend._admin()
        try:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            admin.dispose()

    return exists, drop


def owned_clone_attempts(exists, drop, inner=_attempt):
    """Each attempt gets a fresh healthos_it_ name, unused before it starts. A completed
    attempt must have dropped its own clone; a killed or failed attempt's clone, and only
    that one, is dropped here before any retry. Nothing is enumerated or dropped by prefix."""
    names: list[str] = []

    def attempt(command, directory, env, timeout):
        name = f"healthos_it_{uuid4().hex[:12]}"
        if exists(name):
            raise ChildInfrastructureError(
                f"infrastructure: clone {name} exists before its attempt"
            )
        names.append(name)
        completed = False
        try:
            child = inner([*command, name], directory, env, timeout)
            completed = child.returncode == 0
            return child
        finally:
            if exists(name):
                if completed:
                    drop(name)
                    raise ChildInfrastructureError(
                        f"infrastructure: clone {name} outlived its child"
                    )
                drop(name)
                if exists(name):
                    raise ChildInfrastructureError(f"infrastructure: clone {name} survived cleanup")

    return attempt, names


def _run_child(
    options: Replay, seed: int, scratch: Path, template: str | None, *, stage: str
) -> dict:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": os.environ.get("TMPDIR", str(scratch)),
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT, ROOT / "tests"))),
        "PYTHONHASHSEED": str(seed),
        "PYTHONTZPATH": "",  # Use the locked tzdata wheel, independently of the OS.
        "TZ": ZONE,
        "APP_ENV": "test",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HEALTHOS_E3_RUN": _run_uid(),
    }
    if template is not None:
        env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    # No .env file is read: the bootstrap disables it before any app import.
    command = [
        sys.executable,
        "-B",
        "-c",
        "from test_daily_determinism_site_map import _disable_dotenv; _disable_dotenv(); "
        f"import runpy; runpy.run_module({Path(__file__).stem!r}, run_name='__main__')",
        json.dumps(asdict(options)),
        template or "",
    ]
    attempt, names = owned_clone_attempts(*_clone_admin()) if template else (_attempt, [])

    def fresh(number: int):
        # Each attempt runs in its own scratch directory (and, on PostgreSQL, its own clone).
        directory = scratch / f"{stage.replace(' ', '-')}-attempt-{number}"
        directory.mkdir(parents=True, exist_ok=True)
        return command, directory, env

    child = watched_child(
        None,
        scratch,
        None,
        layer="postgres" if template else "replay",
        label=f"{stage} {options!r}, seed={seed}, {'PostgreSQL' if template else 'SQLite'}",
        attempt=attempt,
        fresh=fresh,
    )
    if child.returncode:
        raise RuntimeError(f"replay child exit {child.returncode}: {child.stderr.decode()}")
    image = json.loads(child.stdout)
    same(names[-1] if names else None, image.pop("clone"), f"{stage} owned clone")
    image["owned_clones"] = list(names)
    return image


def _rank_map(image: dict) -> RankMap:
    return {
        (table, source, name): UUID(identifier) for table, source, name, identifier in image["rank"]
    }


def _literal_tail(fixture: str, selected: list[dict]) -> None:
    ends, total, key = TAILS[int(fixture[-1]) - 1]
    [row] = selected
    sleep = row["sleep"]
    [session] = sleep["sessions"]
    same(
        [
            total,
            total,
            total,
            "main",
            key,
            key,
            "rule",
            False,
            len(ends),
            ["from_normalized_columns"],
            "listed",
            "estimated_asleep_duration",
        ],
        [
            row["selected"]["sleep_seconds"]["value"],
            sleep["total_seconds"],
            session["value"],
            session["role"],
            session["key"],
            sleep["main_session_key"],
            sleep["main_by"],
            sleep["choice_stale"],
            session["evidence"]["count"],
            session["assumptions"],
            sleep["state"],
            row["selected"]["sleep_seconds"]["definition"],
        ],
        fixture,
    )
    [stream] = [s for s in row["streams"] if s["metric"] == "sleep_seconds"]
    same(
        [total, [total], "wake_day", "estimated", ["from_normalized_columns"]],
        [
            stream["value"],
            [o["value"] for o in stream["observations"]],
            stream["time_basis"],
            stream["state"],
            stream["uncertainties"],
        ],
        f"{fixture} observation and stream",
    )


def _alternatives(row: dict) -> None:
    selected = row["selected"]
    expected = {
        "steps": [
            ("GARMIN", "GARMIN", 380.0, "daily_step_total"),
            ("GOOGLE", "HEALTH_KIT", 23, "daily_step_total"),
            ("APPLE", "HEALTH_KIT", 19.0, "daily_step_total"),
        ],
        "sleep_seconds": [
            ("GARMIN", "GARMIN", 10800.0, "estimated_asleep_duration"),
            ("APPLE", "HEALTH_KIT", 10800.0, "estimated_asleep_duration"),
        ],
        "resting_bpm": [
            ("GARMIN", "GARMIN", 57.0, "resting_heart_rate"),
            ("APPLE", "HEALTH_KIT", 63.0, "resting_heart_rate"),
        ],
        "hrv_ms": [("GARMIN", "GARMIN", 40.0, "RMSSD"), ("APPLE", "HEALTH_KIT", 31.0, "SDNN")],
        "spo2": [
            ("GARMIN", "GARMIN", 98.0, "daily_average"),
            ("APPLE", "HEALTH_KIT", 96.0, "mean_distinct_timestamps"),
        ],
    }
    same(
        expected,
        {
            m: [
                [x["provider"], x["source"], x["value"], x["definition"]]
                for x in selected[m]["alternatives"]
            ]
            for m in METRICS
        },
        "mixture winners' ordered alternatives",
    )


def _first_day_streams(row: dict) -> None:
    direct = {
        ("APPLE", "steps"): (19.0, "interval_allocation", "estimated", []),
        ("APPLE", "sleep_seconds"): (10800.0, "wake_day", "estimated", ["from_normalized_columns"]),
        ("APPLE", "resting_bpm"): (63.0, "civil_day_samples", "measured", []),
        ("APPLE", "hrv_ms"): (31.0, "civil_day_samples", "measured", []),
        ("APPLE", "spo2"): (96.0, "civil_day_samples", "measured", []),
        ("GARMIN", "steps"): (380.0, "civil_day_summary", "measured", []),
        ("GARMIN", "sleep_seconds"): (
            10800.0,
            "wake_day",
            "estimated",
            ["from_normalized_columns"],
        ),
        ("GARMIN", "resting_bpm"): (57.0, "civil_day_summary", "measured", []),
        ("GARMIN", "hrv_ms"): (40.0, "civil_day_summary", "measured", []),
        ("GARMIN", "spo2"): (98.0, "civil_day_summary", "measured", []),
    }
    google = {
        ("FITBIT", "hrv_ms"): (31.0, "civil_day_summary", "measured", [], "daily_rmssd"),
        ("FITBIT", "resting_bpm"): (61.0, "civil_day_summary", "measured", [], "daily_resting"),
        ("FITBIT", "sleep_seconds"): (
            10800.0,
            "wake_day",
            "estimated",
            [],
            "session_asleep_estimate",
        ),
        ("FITBIT", "spo2"): (97.0, "civil_day_summary", "measured", [], "daily_average"),
        ("FITBIT", "steps"): (
            45.0,
            "interval_allocation",
            "estimated",
            ["uniform_interval_allocation"],
            "interval_count_prorated",
        ),
        ("HEALTH_KIT", "steps"): (
            23.0,
            "interval_allocation",
            "estimated",
            ["uniform_interval_allocation"],
            "interval_count_prorated",
        ),
    }
    for stream in row["streams"]:
        provider, metric = stream["provider"], stream["metric"]
        observed = [
            stream["value"],
            stream["time_basis"],
            stream["state"],
            stream["uncertainties"],
            [obs["value"] for obs in stream["observations"]],
        ]
        if provider == "GOOGLE":
            source = stream["source_metadata"]["platform"]
            *expected, definition = google.pop((source, metric))
            same(
                definition, stream["definition"], f"{provider} {source} {metric} stream definition"
            )
        else:
            source = stream["source"]
            expected = direct.pop((provider, metric))
        same([*expected, [expected[0]]], observed, f"{provider} {source} {metric} stream literal")
    assert not google and not direct


def _competition_literals(rows: list[dict]) -> None:
    measured = "measured", "civil_day_summary", []
    samples = "measured", "civil_day_samples", []
    wake = "estimated", "wake_day", []
    normalized = "estimated", "wake_day", ["from_normalized_columns"]
    uniform = "estimated", "interval_allocation", ["uniform_interval_allocation"]
    allocated = "estimated", "interval_allocation", []
    # Provider, source and metric identify a stream before comparing any value.
    cases = {
        1: [
            ("GOOGLE", "FITBIT", "hrv_ms", 33.0, *measured, "daily_rmssd", [33.0]),
            ("GOOGLE", "FITBIT", "resting_bpm", 62.0, *measured, "daily_resting", [62.0]),
            (
                "GOOGLE",
                "FITBIT",
                "sleep_seconds",
                10800.0,
                *wake,
                "session_asleep_estimate",
                [10800.0],
            ),
            ("GOOGLE", "FITBIT", "spo2", 98.0, *measured, "daily_average", [98.0]),
            ("GOOGLE", "FITBIT", "steps", 123.0, *uniform, "interval_count_prorated", [123.0]),
            (
                "GOOGLE",
                "HEALTH_KIT",
                "sleep_seconds",
                7200.0,
                *wake,
                "session_asleep_estimate",
                [7200.0],
            ),
        ],
        2: [
            ("GARMIN", "GARMIN", "hrv_ms", 40.0, *measured, "RMSSD", [40.0]),
            ("GARMIN", "GARMIN", "resting_bpm", 57.0, *measured, "resting_heart_rate", [57.0]),
            (
                "GARMIN",
                "GARMIN",
                "sleep_seconds",
                10800.0,
                *normalized,
                "estimated_asleep_duration",
                [10800.0],
            ),
            ("GARMIN", "GARMIN", "spo2", 98.0, *measured, "daily_average", [98.0]),
            ("GARMIN", "GARMIN", "steps", 380.0, *measured, "daily_step_total", [380.0]),
        ],
        3: [
            ("APPLE", "HEALTH_KIT", "hrv_ms", 21.0, *samples, "SDNN", [21.0]),
            ("APPLE", "HEALTH_KIT", "resting_bpm", 58.0, *samples, "resting_heart_rate", [58.0]),
            (
                "APPLE",
                "HEALTH_KIT",
                "sleep_seconds",
                12600.0,
                *normalized,
                "estimated_asleep_duration",
                [12600.0],
            ),
            ("APPLE", "HEALTH_KIT", "spo2", 99.0, *samples, "mean_distinct_timestamps", [99.0]),
            ("APPLE", "HEALTH_KIT", "steps", 85.0, *allocated, "daily_step_total", [85.0]),
        ],
        6: [
            (
                "APPLE",
                "HEALTH_KIT",
                "sleep_seconds",
                10800.0,
                *normalized,
                "estimated_asleep_duration",
                [10800.0],
            ),
        ],
        9: [
            ("APPLE", "HEALTH_KIT", "steps", 146.0, *allocated, "daily_step_total", [146.0]),
            (
                "GOOGLE",
                "FITBIT",
                "sleep_seconds",
                9900.0,
                "estimated",
                "wake_day",
                ["overlap_estimated"],
                "session_asleep_estimate",
                [10800.0, 7200.0],
            ),
        ],
    }
    for offset, expected in cases.items():
        row = rows[offset]
        streams = {}
        for stream in row["streams"]:
            provider, metric = stream["provider"], stream["metric"]
            source = (
                stream["source_metadata"]["platform"] if provider == "GOOGLE" else stream["source"]
            )
            key = provider, source, metric
            assert key not in streams
            streams[key] = [
                stream[field]
                for field in ("value", "state", "time_basis", "uncertainties", "definition")
            ] + [[obs["value"] for obs in stream["observations"]]]
        expected_streams = {(p, source, metric): fields for p, source, metric, *fields in expected}
        assert streams.keys() == expected_streams.keys(), (
            f"{row['date']} competition stream inventory"
        )
        for key, fields in expected_streams.items():
            same(fields, streams[key], f"{row['date']} {' '.join(key)} competition stream")

        # Alternatives expose identity, value and definition. Their other properties
        # belong to the stream with that identity in the same metric and day.
        for metric in METRICS:
            alternatives = (
                [["GOOGLE", "HEALTH_KIT", 7200.0, "estimated_asleep_duration", *wake]]
                if offset == 1 and metric == "sleep_seconds"
                else []
            )
            observed = [
                [
                    alt["provider"],
                    alt["source"],
                    alt["value"],
                    alt["definition"],
                    *streams[alt["provider"], alt["source"], metric][1:4],
                ]
                for alt in row["selected"][metric]["alternatives"]
            ]
            same(alternatives, observed, f"{row['date']} {metric} ordered competition alternatives")


def _winner(
    row: dict, provider: str, source: str, values: dict[str, float], expected: Membership
) -> None:
    """(date, metric, selected provider/source, fixture evidence summary, value) per metric,
    from an explicit metric→value dictionary; the cell's key set is the five metrics."""
    same(sorted(METRICS), sorted(values), "fixture winner metrics")
    same(sorted(METRICS), sorted(row["selected"]), f"{row['date']} selected metrics")
    for metric in METRICS:
        if provider == "GOOGLE":
            members = [
                ref
                for (name, platform, _), pairs in expected.google.items()
                if (name, platform) == (metric, source)
                for _, ref in pairs
            ]
        else:
            members = expected.direct[metric, provider]
        cell = row["selected"][metric]
        same(
            [
                row["date"],
                metric,
                {"provider": provider, "source": source},
                _summary(members),
                values[metric],
            ],
            [row["date"], metric, cell["selected"], cell["evidence"], cell["value"]],
            f"{row['date']} {metric} winner",
        )


def _metric_values(steps, sleep, resting, hrv, oxygen) -> dict[str, float]:
    return {
        "steps": steps,
        "sleep_seconds": sleep,
        "resting_bpm": resting,
        "hrv_ms": hrv,
        "spo2": oxygen,
    }


# Every singleton sleep day: (provider, source, value) of its sole session, from the fixture
# (Google 180 minutes, the Garmin night, the Apple nights and tails). No choice is stored on
# these days, so the 3-hour rule alone decides: main from 10800 s, otherwise no main.
SINGLETON_SLEEP = {
    "single": {0: ("GOOGLE", "FITBIT", 10800.0)},
    "tail1": {0: ("APPLE", "HEALTH_KIT", 10800.0)},
    "tail2": {0: ("APPLE", "HEALTH_KIT", 14400.005)},
    "mixture": {
        0: ("GOOGLE", "FITBIT", 10800.0),
        1: ("GOOGLE", "FITBIT", 10800.0),
        2: ("GARMIN", "GARMIN", 10800.0),
        3: ("APPLE", "HEALTH_KIT", 12600.0),
        7: ("APPLE", "HEALTH_KIT", 10799.999),
        14: ("APPLE", "HEALTH_KIT", 14400.005),
    },
}


def _singleton_roles(rows: list[dict], fixture: str) -> None:
    """Owner, value, role, rule, stale flag and main key of every singleton day."""
    for offset, (provider, source, value) in SINGLETON_SLEEP[fixture].items():
        row = _row_on(rows, str(day(offset)))
        sleep = row["sleep"]
        [session] = sleep["sessions"]
        main = value >= 10800.0
        same(
            [
                "listed",
                provider,
                source,
                value,
                "main" if main else "additional",
                "rule" if main else None,
                False,
                _session_key(session) if main else None,
            ],
            [
                sleep["state"],
                session["selected"]["provider"],
                session["selected"]["source"],
                session["value"],
                session["role"],
                sleep["main_by"],
                sleep["choice_stale"],
                sleep["main_session_key"],
            ],
            f"{row['date']} singleton sleep owner and role",
        )


def _mixture_literals(rows: list[dict], owners: dict, links: Links) -> None:
    for offset, provider, source, values in (
        (0, "GOOGLE", "FITBIT", _metric_values(45, 10800.0, 61.0, 31.0, 97.0)),
        (1, "GOOGLE", "FITBIT", _metric_values(123, 10800.0, 62.0, 33.0, 98.0)),
        (2, "GARMIN", "GARMIN", _metric_values(380.0, 10800.0, 57.0, 40.0, 98.0)),
        (3, "APPLE", "HEALTH_KIT", _metric_values(85.0, 12600.0, 58.0, 21.0, 99.0)),
    ):
        _winner(rows[offset], provider, source, values, links.membership[day(offset)])
    _alternatives(rows[0])
    _first_day_streams(rows[0])
    invalid = rows[4]
    assert invalid["selected_missing_metrics"] == sorted(METRICS)
    for cell in invalid["selected"].values():
        assert (
            cell["selected"],
            cell["value"],
            cell["alternatives"],
            cell["evidence"]["count"],
        ) == (None, None, [], 0)
    for i, total in ((1, 10800.0), (2, 10800.0), (3, 12600.0), (7, 10799.999), (14, 14400.005)):
        [session] = rows[i]["sleep"]["sessions"]
        same(
            [total] * 3,
            [
                rows[i]["sleep"]["total_seconds"],
                session["value"],
                rows[i]["selected"]["sleep_seconds"]["value"],
            ],
            f"sleep totals day {i}",
        )
    same(
        _WAKE_TIE,
        _sleep_observation_owners(_fitbit_sleep(rows[9]), evidence=True),
        "2026-10-08 FITBIT sleep observation ownership",
    )
    same(
        ["sleep.a957c9e5bf3590d369d0795f9d57fc01", "sleep.e612f8da7f2fc55febf80957489b8deb"],
        [item["key"] for item in rows[9]["sleep"]["sessions"]],
        "2026-10-08 session keys",
    )
    same(
        "sleep.d4225b332bb2938d551eb6426a754983",
        rows[3]["sleep"]["main_session_key"],
        "2026-10-02 main session key",
    )
    tied_wake = rows[9]["sleep"]
    same(
        [
            9900.0,
            9900.0,
            [
                ["2026-10-08T01:00:00.000000Z", "2026-10-08T05:00:00.000000Z", 10800.0, "main"],
                [
                    "2026-10-08T02:00:00.000000Z",
                    "2026-10-08T05:00:00.000000Z",
                    7200.0,
                    "additional",
                ],
            ],
        ],
        [
            tied_wake["total_seconds"],
            rows[9]["selected"]["sleep_seconds"]["value"],
            [[s["start"], s["end"], s["value"], s["role"]] for s in tied_wake["sessions"]],
        ],
        "site 06 same-platform wake tie",
    )
    grouped = rows[5]["sleep"]
    same(
        [
            ["2026-10-03T23:50:00.000000Z", "2026-10-04T00:05:00.000000Z", 900.0, "main"],
            ["2026-10-04T01:00:00.000000Z", "2026-10-04T04:15:00.000000Z", 11700.0, "additional"],
        ],
        sorted([s["start"], s["end"], s["value"], s["role"]] for s in grouped["sessions"]),
        "day 5 session owners and values",
    )
    same(
        [12600.0, 12600.0],
        [grouped["total_seconds"], rows[5]["selected"]["sleep_seconds"]["value"]],
        "disjoint nap and 65-member Apple sleep",
    )
    contributors = _watch_session(rows[5])["evidence"]
    assert [contributors["count"], len(contributors["ids"]), contributors["complete"]] == [
        65,
        64,
        False,
    ]
    same(
        ["listed", "user", False, ["main", "additional"]],
        _choice_state(rows[5]),
        "day 5 final state with valid nap choice",
    )
    same(
        ["listed", "rule", True, ["main", "additional"]],
        _choice_state(rows[6]),
        "day 6 final state with ambiguous choice",
    )
    tie = rows[6]["sleep"]
    assert tie["choice_stale"] and tie["main_by"] == "rule"
    same(
        [["main", ["Alpha"], 10800.0], ["additional", ["Beta", "Beta"], 10800.0]],
        [
            [item["role"], sorted(owners[ref] for ref in item["evidence"]["ids"]), item["value"]]
            for item in tie["sessions"]
        ],
        "day 6 session owners and values",
    )
    assert rows[7]["sleep"]["main_by"] is None
    assert rows[7]["selected"]["steps"]["value"] == 0
    assert rows[8]["selected"]["hrv_ms"]["value"] is None
    same(97.0, rows[8]["selected"]["spo2"]["value"], "site 13 exact oxygen mean")
    for offset, value, basis in (
        (8, 2.0, "interval_allocation"),
        (9, 146.0, "interval_allocation"),
        (10, 0.0, "civil_day_summary"),
        (11, 0.0, "interval_allocation"),
    ):
        [stream] = [s for s in rows[offset]["streams"] if s["metric"] == "steps"]
        same(
            [value, value, basis, [value]],
            [
                rows[offset]["selected"]["steps"]["value"],
                stream["value"],
                stream["time_basis"],
                [o["value"] for o in stream["observations"]],
            ],
            f"Apple step literal day {offset}",
        )
    for offset, share, rounded in ((12, 0.5, 0), (13, 2.5, 2)):
        [stream] = rows[offset]["streams"]
        same(
            [rounded, share, [share]],
            [
                rows[offset]["selected"]["steps"]["value"],
                stream["value"],
                [o["value"] for o in stream["observations"]],
            ],
            f"site 15 exact half-share day {offset}",
        )
    _competition_literals(rows)


def _canonical_literals(rows: list[dict], fixture: str) -> None:
    if fixture.startswith("tail"):
        assert not any(stream["metric"] == "sleep_seconds" for stream in rows[0]["streams"])
        return
    if fixture == "single":
        [row] = rows
        assert row["missing_metrics"] == []
        return
    sleep = [stream for stream in rows[1]["streams"] if stream["metric"] == "sleep_seconds"]
    assert len(sleep) == 2
    measured = {stream["source_metadata"]["platform"]: stream for stream in sleep}
    for platform, seconds in (("FITBIT", 10800.0), ("HEALTH_KIT", 7200.0)):
        stream = measured[platform]
        same(
            [seconds, [seconds], "session_asleep_estimate", "estimated", []],
            [
                stream["value"],
                [obs["value"] for obs in stream["observations"]],
                stream["definition"],
                stream["state"],
                stream["uncertainties"],
            ],
            "site 09 exact Google sleep observation",
        )
    tie = _fitbit_sleep(rows[9])
    same(
        [9900.0, [owner[:5] + owner[6:] for owner in _WAKE_TIE]],
        [tie["value"], [o[:5] + o[6:] for o in _sleep_observation_owners(tie, evidence=False)]],
        "2026-10-08 canonical FITBIT sleep observations",
    )
    for offset, share in ((12, 0.5), (13, 2.5)):
        [stream] = rows[offset]["streams"]
        same(
            [
                share,
                [share],
                "interval_count_prorated",
                "estimated",
                ["uniform_interval_allocation"],
            ],
            [
                stream["value"],
                [obs["value"] for obs in stream["observations"]],
                stream["definition"],
                stream["state"],
                stream["uncertainties"],
            ],
            f"site 15 exact canonical share day {offset}",
        )


def _public_envelope(dump: dict) -> dict:
    return dump | {
        "days": [{k: v for k, v in day.items() if k != "result"} for day in dump["days"]]
    }


def _check_public_selected(dump: dict, rows: list[dict], tag: str) -> None:
    for row, item in zip(rows, dump["days"], strict=True):
        same(row["date"], item["date"], f"{tag} selected public date")
        same(
            {key: value for key, value in row.items() if key != "_scoped_input_members"},
            item["result"],
            f"{tag} {row['date']} selected public versus persisted",
        )


def _cross_check(
    reference: dict,
    candidate: dict,
    options: Replay,
    *,
    postgres: bool,
    control: dict | None = None,
) -> None:
    same(reference["history"], candidate["history"], "retained evidence and revision order")
    same(reference["methods"], candidate["methods"], "cache method keys")
    canonical, selected = reference["methods"]
    archive = invented(options.fixture)
    ranks = _rank_map(candidate)
    common = {key: UUID(int=i) for i, key in enumerate(sorted(ranks), 1)}
    assert (ranks != common) == options.reverse_rank
    actual_links = fixture_links(archive, candidate["history"], ranks, common)
    reference_links = fixture_links(archive, reference["history"], _rank_map(reference), common)
    base = reference["images"][0]["wide"]
    baseline_selected = base["persisted"][selected]
    expected_google = google_tuples(archive, candidate["history"])
    for alternate, image in enumerate(candidate["images"]):
        for entry in ("wide", "fresh"):
            current = image[entry]
            tag = f"scan {alternate}, {entry}"
            same(candidate["images"][0]["wide"], current, f"{tag} unchanged local IDs")
            same(
                base["keys_and_counts"], current["keys_and_counts"], f"{tag} keys and build counts"
            )
            same(base["public"][canonical], current["public"][canonical], f"{tag} canonical public")
            same(
                base["persisted"][canonical],
                current["persisted"][canonical],
                f"{tag} canonical storage",
            )
            _canonical_literals(current["persisted"][canonical], options.fixture)
            rows = current["persisted"][selected]
            selected_dump = current["public"][selected]
            _check_public_selected(selected_dump, rows, tag)
            same(
                _public_envelope(base["public"][selected]),
                _public_envelope(selected_dump),
                f"{tag} selected public envelope",
            )
            if ranks == common or options.fixture == "single":
                same(
                    base["public"][selected], current["public"][selected], f"{tag} selected public"
                )
            if ranks == common:
                same(baseline_selected, rows, f"{tag} selected persisted")
            for old, new in zip(baseline_selected, rows, strict=True):
                site = f"{new['date']} {tag}"
                _check_membership(old, reference_links.membership[date.fromisoformat(old["date"])])
                _check_membership(new, actual_links.membership[date.fromisoformat(new["date"])])
                same(without_links(old), without_links(new), f"{site} D01–D12 content")
                same(
                    map_links(old, reference_links),
                    map_links(new, actual_links),
                    f"{site} mapped full result",
                )
            if options.fixture == "single":
                _winner(
                    rows[0],
                    "GOOGLE",
                    "FITBIT",
                    _metric_values(45, 10800.0, 61.0, 31.0, 97.0),
                    actual_links.membership[day(0)],
                )
                assert all(cell["evidence"]["count"] == 1 for cell in rows[0]["selected"].values())
            elif options.fixture.startswith("tail"):
                _literal_tail(options.fixture, rows)
            elif options.fixture == "mixture":
                _mixture_literals(rows, candidate["owners"], actual_links)
                if options.reverse_rank:
                    before = _watch_session(baseline_selected[5])["evidence"]
                    after = _watch_session(rows[5])["evidence"]
                    assert before["digest"] != after["digest"]
                    assert before["ids"] != after["ids"]
            # Every singleton day's owner and role, after the specific checks above.
            _singleton_roles(rows, options.fixture)
            # Every Google observation against the fixture, after the specific checks above.
            for row in rows:
                check_google_tuples(row, expected_google, evidence=True)
            for row in current["persisted"][canonical]:
                check_google_tuples(row, expected_google, evidence=False)
        same(
            recovered_members(reference["images"][0]["recovered"], reference_links),
            recovered_members(image["recovered"], actual_links),
            "recovered days",
        )
        same([], image["withdrawn"], "days withdrawn by the sealed read")
    if options.fixture == "mixture":
        _verify_scans(reference, candidate, options, postgres=postgres, control=control)


# Apple projection rows of the mixture per table, and the Garmin raw records.
HEAP_LENGTHS = {
    "sleep_sessions": 77,
    "steps": 10,
    "resting_heart_rate": 2,
    "heart_rate_variability": 4,
    "oxygen_saturation": 4,
}
GARMIN_HEAP = list(range(1, 12))


def _heap_pair(control: dict, candidate: dict) -> None:
    """The reversed load against its own forward control: same batch, rank and seed."""
    for image in (control, candidate):
        same(sorted(HEAP_LENGTHS), sorted(image["heap"]), "heap pair Apple tables")
        for table, keys in image["heap"].items():
            assert len(keys) == HEAP_LENGTHS[table] == len(set(keys)), (table, len(keys))
    for table, keys in control["heap"].items():
        same(keys[::-1], candidate["heap"][table], f"{table} heap reversed against its control")
    same(GARMIN_HEAP, control["garmin_heap"], "Garmin control heap")
    # The final pending revision keeps its arrival position, after publication.
    same([*GARMIN_HEAP[:-1][::-1], GARMIN_HEAP[-1]], candidate["garmin_heap"], "Garmin heap")
    assert control["backend"] is not None and candidate["backend"] is not None


def _verify_scans(
    reference: dict, candidate: dict, options: Replay, *, postgres: bool, control: dict | None
) -> None:
    forward, alternate = candidate["scans"]
    if postgres:
        assert forward["backend"] == alternate["backend"]
        assert forward["plan"] != alternate["plan"]
        assert forward["reader_plan"] != alternate["reader_plan"]
    else:
        assert forward["heap"] == alternate["heap"][::-1]
    assert forward["wake"] != alternate["wake"]
    if options.reverse_load:
        if postgres:
            # Never the default reference: only the same batch, rank and seed is a heap pair.
            assert control is not None, "PostgreSQL reverse load without its heap control"
            same(asdict(replace(options, reverse_load=False)), control["options"], "control")
            same(candidate["seed"], control["seed"], "heap control startup seed")
            for image in (control, candidate):
                same(image["scans"][0]["heap"], image["scans"][1]["heap"], "heap across scans")
            for alternate in (0, 1):
                _heap_pair(control["scans"][alternate], candidate["scans"][alternate])
        else:
            assert reference["scans"][0]["heap"] != forward["heap"]


def replay_reference(scratch: Path, template: str | None = None):
    if template is not None and not PLUGIN["active"]:
        pytest.fail(
            "the PostgreSQL replay gate needs the E3 reporter and limits: "
            "pytest -p test_daily_determinism_site_map ..."
        )
    images: dict[str, dict] = {}

    def reference(fixture: str) -> dict:
        if fixture not in images:
            images[fixture] = _run_child(Replay(fixture), 1, scratch, template, stage="reference")
        return images[fixture]

    return reference


@pytest.fixture(scope="session")
def sqlite_replay_reference(tmp_path_factory):
    return replay_reference(tmp_path_factory.mktemp("sqlite-replay-reference"))


def _pg_receipt(options: Replay, seed: int, candidate: dict, control: dict | None) -> dict:
    """What a PostgreSQL replay item proved, for the controller's matched-server receipt."""
    receipt: dict = {
        "options": asdict(options),
        "seed": seed,
        "server": sorted({scan["server"] for scan in candidate["scans"]}),
        "clones": candidate["owned_clones"],
        "plans": len({wire(scan["plan"]) for scan in candidate["scans"]}),
        "pair": control is not None,
    }
    if control is not None:
        receipt |= {
            "control_server": sorted({scan["server"] for scan in control["scans"]}),
            "control_clones": control["owned_clones"],
            "reversed_heaps": sorted(candidate["scans"][0]["heap"]),
            "heap_lengths": {
                table: len(keys) for table, keys in sorted(candidate["scans"][0]["heap"].items())
            },
            "garmin_tail": candidate["scans"][0]["garmin_heap"][-1],
        }
    return receipt


def run_replay(
    options: Replay, seed: int, scratch: Path, reference: dict, template=None
) -> dict | None:
    """Run and check one replay item; on PostgreSQL return its receipt."""
    candidate = _run_child(options, seed, scratch, template, stage="candidate")
    same(asdict(options), candidate["options"], "candidate options")
    same(str(seed), candidate["seed"], "candidate startup seed")
    assert (reference["hash"] != candidate["hash"]) == (seed != 1)
    assert reference["tzdata"] == candidate["tzdata"]
    control = None
    if template is not None and options.fixture == "mixture" and options.reverse_load:
        # A fresh clone with the same batch, rank and seed, loaded forward.
        control = _run_child(
            replace(options, reverse_load=False), seed, scratch, template, stage="heap control"
        )
        _cross_check(reference, control, replace(options, reverse_load=False), postgres=True)
    _cross_check(reference, candidate, options, postgres=template is not None, control=control)
    if seed == 2:
        same_rank = (
            reference
            if options == Replay(options.fixture)
            else _run_child(options, 1, scratch, template, stage="seed peer")
        )
        same(same_rank["rank"], candidate["rank"], "same-rank seed identifiers")
        same(same_rank["images"], candidate["images"], "same-rank seed images")
    return _pg_receipt(options, seed, candidate, control) if template is not None else None


@pytest.mark.parametrize(("options", "seed"), CASES)
def test_daily_replay_bytes_by_rank_scan_seed(options, seed, tmp_path, sqlite_replay_reference):
    run_replay(options, seed, tmp_path, sqlite_replay_reference(options.fixture))


def _one(items, matches, what: str):
    """The single entity a corruption names; never a list position."""
    found = [item for item in items if matches(item)]
    assert len(found) == 1, (what, len(found))
    return found[0]


def _row_on(rows: list[dict], civil: str) -> dict:
    return _one(rows, lambda row: row["date"] == civil, f"row {civil}")


def _stream_of(row: dict, metric: str, provider: str, platform: str | None = None) -> dict:
    return _one(
        row["streams"],
        lambda item: (
            item["metric"] == metric
            and item.get("provider", "GOOGLE") == provider
            and (platform is None or item["source_metadata"]["platform"] == platform)
        ),
        f"{row['date']} {provider} {platform} {metric} stream",
    )


def _session_at(row: dict, provider: str, source: str, start: str, end: str) -> dict:
    return _one(
        row["sleep"]["sessions"],
        lambda item: (
            (item["selected"]["provider"], item["selected"]["source"], item["start"], item["end"])
            == (provider, source, start, end)
        ),
        f"{row['date']} {provider} {source} session {start}",
    )


def _changed(before, after, what: str) -> None:
    assert wire(before) != wire(after), f"no real change: {what}"


_D0, _D1, _D3 = "2026-09-29", "2026-09-30", "2026-10-02"


def _mutate_image(image: dict, methods: list[str], mutation: str) -> None:
    canonical, selected = methods
    if mutation == "canonical":
        # 30 Sep FITBIT resting in the canonical card.
        stream = _stream_of(_row_on(image["persisted"][canonical], _D1), "resting_bpm", "GOOGLE")
        before = stream["value"]
        stream["value"] = 9876.0
        _changed(before, stream["value"], mutation)
        return
    dump = image["public"][selected]
    if mutation == "public":
        cell = _row_on(dump["days"], _D0)["result"]["selected"]["steps"]
        before = cell["value"]
        cell["value"] = 9876
        _changed(before, cell["value"], mutation)
        return
    rows = image["persisted"][selected]
    civil = "2026-10-04" if mutation == "prefix" else _D0
    row = _row_on(rows, civil)
    before = deepcopy(row)
    if mutation in ("last_bit", "role"):
        # 29 Sep FITBIT night: its last bit, or its role.
        session = _session_at(
            row, "GOOGLE", "FITBIT", "2026-09-29T01:00:00.000000Z", "2026-09-29T05:00:00.000000Z"
        )
        if mutation == "last_bit":
            session["value"] = nextafter(session["value"], inf)
        else:
            session["role"] = "additional"
    elif mutation == "count":
        row["selected"]["steps"]["evidence"]["count"] += 1
    elif mutation == "basis":
        _stream_of(row, "resting_bpm", "APPLE")["time_basis"] = "interval_allocation"
    elif mutation == "order":
        # Two located streams exchange their places.
        first = _stream_of(row, "hrv_ms", "GOOGLE", "FITBIT")
        second = _stream_of(row, "resting_bpm", "GOOGLE", "FITBIT")
        i, j = row["streams"].index(first), row["streams"].index(second)
        row["streams"][i], row["streams"][j] = second, first
    elif mutation == "alternative":
        alternative = _one(
            row["selected"]["steps"]["alternatives"],
            lambda item: item["provider"] == "GARMIN",
            "29 Sep Garmin steps alternative",
        )
        alternative["value"] = 381.0
    elif mutation == "index":
        [charge] = [
            item
            for item in row["_scoped_input_members"]
            if item[0] == "apple_raw_records" and item[3] == ["apple.steps"]
        ]
        charge[3] = ["garmin.hrv_ms"]
    elif mutation == "digest":
        row["selected"]["steps"]["evidence"]["digest"] = "wrong"
    elif mutation == "prefix":
        sample = _watch_session(row)["evidence"]["ids"]
        sample[0], sample[1] = sample[1], sample[0]
    else:
        raise AssertionError(mutation)
    _changed(before, row, mutation)
    _row_on(dump["days"], civil)["result"] = {
        key: value for key, value in row.items() if key != "_scoped_input_members"
    }


def _mutate_recovery(scan: dict) -> None:
    """The 2 Oct recovered Apple night (the Watch's 12600 s)."""
    day_entry = _one(scan["recovered"], lambda item: item[0] == _D3, "2 Oct recovery")
    night = _one(
        day_entry[1],
        lambda item: item[:2] == ["2026-10-02T01:00:00.000000Z", "2026-10-02T05:00:00.000000Z"],
        "2 Oct recovered night",
    )
    before = night[2]
    assert before == 12600.0, before  # the Watch's 3.5 h asleep in the fixture
    night[2] = 9876.0
    _changed(before, night[2], "recovery")


@pytest.fixture(scope="session")
def reverse_mixture(tmp_path_factory):
    options = Replay("mixture", reverse_rank=True)
    return _run_child(
        options, 1, tmp_path_factory.mktemp("reverse-mixture"), None, stage="corruption control"
    )


@pytest.mark.parametrize(
    ("mutation", "failure"),
    [
        ("last_bit", "D01–D12 content"),
        ("role", "D01–D12 content"),
        ("count", "D01–D12 content"),
        ("basis", "D01–D12 content"),
        ("order", "D01–D12 content"),
        ("alternative", "D01–D12 content"),
        ("canonical", "canonical storage"),
        ("public", "selected public versus persisted"),
        ("index", "fixture charge scope membership"),
        ("digest", "D02–D03 steps evidence"),
        ("prefix", "D04–D05 session evidence"),
        ("recovery", "recovered days"),
    ],
)
def test_daily_replay_rejects_one_field_change(
    mutation, failure, sqlite_replay_reference, reverse_mixture
):
    reference, changed = sqlite_replay_reference("mixture"), deepcopy(reverse_mixture)
    for scan in changed["images"]:
        if mutation == "recovery":
            _mutate_recovery(scan)
        else:
            for entry in ("wide", "fresh"):
                _mutate_image(scan[entry], changed["methods"], mutation)
    with pytest.raises(AssertionError, match=failure):
        _cross_check(reference, changed, Replay("mixture", reverse_rank=True), postgres=False)


def _swap_sleep_witnesses(image: dict, selected: str, kind: str) -> None:
    row = _row_on(image["persisted"][selected], "2026-10-08")
    if kind == "observation":
        stream = _stream_of(row, "sleep_seconds", "GOOGLE", "FITBIT")
        first, second = (
            _one(stream["observations"], lambda obs, n=name: obs["record"] == n, name)
            for name in ("synthetic/sleep/wake-tie-1", "synthetic/sleep/wake-tie-2")
        )
        for field in ("record", "evidence_id"):
            first[field], second[field] = second[field], first[field]
    else:
        first, second = (
            _session_at(row, "GOOGLE", "FITBIT", start, "2026-10-08T05:00:00.000000Z")
            for start in ("2026-10-08T01:00:00.000000Z", "2026-10-08T02:00:00.000000Z")
        )
        first["evidence"], second["evidence"] = second["evidence"], first["evidence"]
        for session in (first, second):
            session["session_id"] = _session_identifier(session, session["evidence"]["digest"])
    _row_on(image["public"][selected]["days"], "2026-10-08")["result"] = {
        key: value for key, value in row.items() if key != "_scoped_input_members"
    }


@pytest.mark.parametrize("kind", ("observation", "session"))
def test_daily_replay_rejects_symmetric_evidence_swap(
    kind, sqlite_replay_reference, reverse_mixture
):
    reference, changed = deepcopy(sqlite_replay_reference("mixture")), deepcopy(reverse_mixture)
    for build in (reference, changed):
        selected = build["methods"][1]
        for scan in build["images"]:
            for entry in ("wide", "fresh"):
                _swap_sleep_witnesses(scan[entry], selected, kind)
    identity = "Google observation" if kind == "observation" else "session"
    with pytest.raises(AssertionError, match=f"2026-10-08 fixture {identity} identity evidence"):
        _cross_check(reference, changed, Replay("mixture", reverse_rank=True), postgres=False)


def _watch_session(row: dict) -> dict:
    """The 4 Oct Watch night, located by its interval, never by position."""
    [watch] = [
        item
        for item in row["sleep"]["sessions"]
        if (item["start"], item["end"])
        == ("2026-10-04T01:00:00.000000Z", "2026-10-04T04:15:00.000000Z")
    ]
    return watch


def _fitbit_sleep(row: dict) -> dict:
    [stream] = [
        stream
        for stream in row["streams"]
        if stream["metric"] == "sleep_seconds"
        and stream.get("provider", "GOOGLE") == "GOOGLE"
        and stream["source_metadata"]["platform"] == "FITBIT"
    ]
    return stream


def _change_ownership_row(row: dict, kind: str) -> None:
    """One symmetric ownership change, located by date and owner, never by list position."""
    if kind == "observation-spans":
        # Review round 3: both 8 Oct observations exchange interval, record and evidence.
        first, second = _fitbit_sleep(row)["observations"]
        for field in ("start", "end", "source_start", "source_end", "record", "evidence_id"):
            first[field], second[field] = second[field], first[field]
    elif kind == "session-keys":
        # Review round 3: the two 8 Oct session keys exchanged, the main key following.
        first, second = row["sleep"]["sessions"]
        first["key"], second["key"] = second["key"], first["key"]
        [main] = [item for item in row["sleep"]["sessions"] if item["role"] == "main"]
        row["sleep"]["main_session_key"] = main["key"]
    elif kind == "apple-night-value":
        # Review round 3: the 2 Oct Apple night of 12600 s becomes 999 s.
        [session] = row["sleep"]["sessions"]
        session["value"] = 999.0
    elif kind == "beta-value":
        [beta] = [item for item in row["sleep"]["sessions"] if item["role"] == "additional"]
        beta["value"] = 999.0
    elif kind == "nap-watch-values":
        nap, watch = sorted(row["sleep"]["sessions"], key=lambda item: item["value"])
        nap["value"], watch["value"] = watch["value"], nap["value"]
    elif kind == "google-observation-value":
        # 6 Oct FITBIT zero steps: the observation and its stream become 5 (the cell stays 0).
        [stream] = [
            item
            for item in row["streams"]
            if item["metric"] == "steps"
            and item.get("provider") == "GOOGLE"
            and item["source_metadata"]["platform"] == "FITBIT"
        ]
        [obs] = stream["observations"]
        assert obs["record"] == "synthetic/steps/zero" and obs["value"] == 0.0
        obs["value"] = stream["value"] = 5.0
    elif kind == "scalar-start-null":
        # 3 Oct zero resting summary: a start key appears, null, where the fixture has none.
        [stream] = [
            item
            for item in row["streams"]
            if item["metric"] == "resting_bpm" and item["source_metadata"]["platform"] == "FITBIT"
        ]
        [obs] = [item for item in stream["observations"] if item["record"].endswith("/zero")]
        assert "start" not in obs
        obs["start"] = None
    elif kind == "extra-selected-metric":
        # 29 Sep: a sixth selected cell beside the five metrics.
        assert "weight" not in row["selected"]
        row["selected"]["weight"] = deepcopy(row["selected"]["steps"])
    elif kind == "canonical-values":
        first, second = _fitbit_sleep(row)["observations"]
        first["value"], second["value"] = second["value"], first["value"]
    else:
        raise AssertionError(kind)


OWNERSHIP_CHANGES = {
    "observation-spans": ("selected", 9, "2026-10-08 FITBIT sleep observation ownership"),
    "session-keys": ("selected", 9, "2026-10-08 session key"),
    "apple-night-value": ("selected", 3, "sleep totals day 3"),
    "beta-value": ("selected", 6, "day 6 session owners and values"),
    "nap-watch-values": ("selected", 5, "day 5 session owners and values"),
    "canonical-values": ("canonical", 9, "2026-10-08 canonical FITBIT sleep observations"),
    "google-observation-value": ("selected", 7, "2026-10-06 Google observation tuples"),
    "extra-selected-metric": ("selected", 0, "2026-09-29 selected metrics"),
    "scalar-start-null": ("canonical", 4, "2026-10-03 Google observation tuples"),
}


@pytest.mark.parametrize("kind", sorted(OWNERSHIP_CHANGES))
def test_daily_replay_rejects_symmetric_ownership_change(
    kind, sqlite_replay_reference, reverse_mixture
):
    """Both builds, every scan, wide and fresh, persisted and public: only a literal fixture
    owner check can see a change made identically on both sides."""
    method, index, failure = OWNERSHIP_CHANGES[kind]
    reference, changed = deepcopy(sqlite_replay_reference("mixture")), deepcopy(reverse_mixture)
    for build in (reference, changed):
        name = build["methods"][1 if method == "selected" else 0]
        for scan in build["images"]:
            for entry in ("wide", "fresh"):
                image = scan[entry]
                civil = str(day(index))
                row = _row_on(image["persisted"][name], civil)
                _change_ownership_row(row, kind)
                _row_on(image["public"][name]["days"], civil)["result"] = {
                    key: value for key, value in row.items() if key != "_scoped_input_members"
                }
    with pytest.raises(AssertionError, match=failure):
        _cross_check(reference, changed, Replay("mixture", reverse_rank=True), postgres=False)


@pytest.mark.parametrize("kind", ("stream", "alternative"))
def test_daily_replay_rejects_symmetric_losing_sleep_change(
    kind, sqlite_replay_reference, reverse_mixture
):
    reference, changed = deepcopy(sqlite_replay_reference("mixture")), deepcopy(reverse_mixture)
    for build in (reference, changed):
        selected = build["methods"][1]
        for scan in build["images"]:
            for entry in ("wide", "fresh"):
                image = scan[entry]
                row = _row_on(image["persisted"][selected], _D1)
                if kind == "stream":
                    loser = _stream_of(row, "sleep_seconds", "GOOGLE", "HEALTH_KIT")
                    [obs] = loser["observations"]
                    loser["value"] = obs["value"] = 999.0
                else:
                    loser = _one(
                        row["selected"]["sleep_seconds"]["alternatives"],
                        lambda item: (item["provider"], item["source"]) == ("GOOGLE", "HEALTH_KIT"),
                        "30 Sep HEALTH_KIT sleep alternative",
                    )
                    loser["value"] = 999.0
                _row_on(image["public"][selected]["days"], _D1)["result"] = {
                    key: value for key, value in row.items() if key != "_scoped_input_members"
                }
    check = (
        "GOOGLE HEALTH_KIT sleep_seconds competition stream"
        if kind == "stream"
        else ("sleep_seconds ordered competition alternatives")
    )
    with pytest.raises(ReplayMismatch, match=f"2026-09-30 {check}"):
        _cross_check(reference, changed, Replay("mixture", reverse_rank=True), postgres=False)


def _invented_heaps(order) -> dict:
    return {
        "heap": {
            table: order([f"{table}-{i}" for i in range(n)]) for table, n in HEAP_LENGTHS.items()
        },
        "garmin_heap": GARMIN_HEAP if order is list else [*GARMIN_HEAP[:-1][::-1], GARMIN_HEAP[-1]],
        "backend": 1,
        "plan": ["Index Scan"],
        "reader_plan": ["Index"],
    }


def _reversed(keys: list) -> list:
    return keys[::-1]


def test_heap_pair_contract():
    """Invented heap vectors: only the exact reversal of the same-batch control passes."""
    control, candidate = _invented_heaps(list), _invented_heaps(_reversed)
    _heap_pair(control, candidate)
    absent = deepcopy(candidate)
    absent["heap"].pop("steps")
    unchanged = deepcopy(candidate)
    unchanged["heap"]["oxygen_saturation"] = control["heap"]["oxygen_saturation"]
    swapped = deepcopy(candidate)
    first, second, *rest = swapped["heap"]["sleep_sessions"]
    swapped["heap"]["sleep_sessions"] = [second, first, *rest]
    tail = deepcopy(candidate)
    tail["garmin_heap"] = GARMIN_HEAP[::-1]
    duplicate = deepcopy(candidate)
    duplicate["heap"]["resting_heart_rate"] = ["resting_heart_rate-0"] * 2
    for broken in (absent, unchanged, swapped, tail, duplicate):
        with pytest.raises(AssertionError):
            _heap_pair(control, broken)


class _FakeServer:
    """Invented clone catalogue for the ownership contract; no server is opened."""

    def __init__(self, *, stuck: bool = False):
        self.names: set[str] = set()
        self.dropped: list[str] = []
        self.stuck = stuck

    def exists(self, name: str) -> bool:
        return name in self.names

    def drop(self, name: str) -> None:
        self.dropped.append(name)
        if not self.stuck:
            self.names.discard(name)


def _child_outcomes(server: _FakeServer, *outcomes: str):
    results = iter(outcomes)

    def inner(command, directory, env, timeout):
        name, outcome = command[-1], next(results)
        server.names.add(name)  # the child creates its clone first
        if outcome == "killed":
            raise subprocess.TimeoutExpired(command, timeout)
        if outcome in ("clean", "failed"):
            server.names.discard(name)  # its own finally dropped it
        return subprocess.CompletedProcess(command, 0 if outcome != "failed" else 1, b"", b"")

    return inner


@pytest.mark.parametrize(
    ("outcomes", "error"),
    [
        (("clean",), None),
        (("killed", "clean"), None),
        (("killed", "killed"), "child exceeded 140 s"),
        (("leaked",), "outlived its child"),
        (("failed",), None),
    ],
)
def test_pg_clone_ownership_contract(outcomes, error, monkeypatch, tmp_path):
    """No clone outlives its attempt; a killed attempt's clone alone is dropped before retry."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"clones-{uuid4().hex}")
    server = _FakeServer()
    attempt, names = owned_clone_attempts(
        server.exists, server.drop, _child_outcomes(server, *outcomes)
    )
    try:
        watched_child(["child"], tmp_path, {}, layer="postgres", label="probe", attempt=attempt)
    except ChildInfrastructureError as exc:
        assert error is not None and error in str(exc), exc
    else:
        assert error is None
    assert len(names) == len(outcomes) and len(set(names)) == len(names)
    assert all(name.startswith("healthos_it_") and len(name) == 24 for name in names)
    assert server.names == set(), "a clone outlived its attempt"
    dropped = [
        name
        for name, outcome in zip(names, outcomes, strict=True)
        if outcome in ("killed", "leaked")
    ]
    assert server.dropped == dropped


def test_pg_clone_ownership_refuses_foreign_and_stuck_clones(monkeypatch, tmp_path):
    """An existing name is never adopted, and a clone that survives cleanup stops the gate."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"clones-{uuid4().hex}")
    server = _FakeServer()
    attempt, names = owned_clone_attempts(
        server.exists, server.drop, _child_outcomes(server, "clean")
    )
    real = uuid4

    def taken():
        value = real()
        server.names.add(f"healthos_it_{value.hex[:12]}")
        return value

    with patch(f"{__name__}.uuid4", taken), pytest.raises(ChildInfrastructureError, match="exists"):
        attempt(["child"], tmp_path, {}, 1)
    assert server.dropped == []
    stuck = _FakeServer(stuck=True)
    attempt, names = owned_clone_attempts(
        stuck.exists, stuck.drop, _child_outcomes(stuck, "killed")
    )
    with pytest.raises(ChildInfrastructureError, match="survived cleanup"):
        attempt(["child"], tmp_path, {}, 1)
    assert stuck.dropped == names


def test_heap_control_request_is_same_batch_rank_and_seed(monkeypatch, tmp_path):
    """run_replay asks for the forward control of the same batch, rank and seed on PostgreSQL."""
    requests, checks = [], []
    options = Replay("mixture", reverse_rank=True, reverse_load=True, batch=1)

    def fake_child(requested, seed, scratch, template, *, stage):
        requests.append((requested, seed, template, stage))
        return {
            "options": asdict(requested),
            "seed": str(seed),
            "hash": seed,
            "tzdata": "x",
            "rank": [],
            "images": [],
            "owned_clones": [f"healthos_it_{stage[:4]}"],
            "scans": [
                {"server": "start", "plan": [name], "heap": {"steps": []}, "garmin_heap": [11]}
                for name in ("index", "seq")
            ],
        }

    def fake_cross(reference, candidate, checked, *, postgres, control=None):
        checks.append((checked, postgres, control))

    monkeypatch.setattr(sys.modules[__name__], "_run_child", fake_child)
    monkeypatch.setattr(sys.modules[__name__], "_cross_check", fake_cross)
    receipt = run_replay(options, 2, tmp_path, {"hash": 1, "tzdata": "x"}, template="template")
    assert receipt is not None and receipt["pair"] and receipt["plans"] == 2
    assert receipt["control_clones"] == ["healthos_it_heap"]
    stages = [stage for *_, stage in requests]
    assert stages[:2] == ["candidate", "heap control"]
    assert requests[1][:3] == (replace(options, reverse_load=False), 2, "template")
    assert checks[-1][2] is not None and checks[-1][2]["options"] == asdict(requests[1][0])
    assert checks[-1][0] == options and checks[-1][1] is True


async def test_demo_identical_sessions_keep_their_logical_owner():
    """Two DEMO sessions identical in every published field (span, duration, awake, method)
    share one choice key. Expected from the fixture and the role rule (ties keep the first
    of (key, method, start, end, identity), the identity being the logical record): sleep:p
    is main and published first under either UUID rank. Each witness names its own local
    projection UUID, so owners are compared after resolving the UUIDs to their records."""
    from support.daily_validity_sleep import DAY, add_projections, clock, projection

    for reverse in (False, True):
        owners = {str(UUID(int=i)): key for i, key in enumerate(sorted("pq", reverse=reverse), 1)}
        async with _sqlite_sessions() as sessions:
            rows = [
                projection(
                    key,
                    clock("01:00:00"),
                    clock("05:00:00"),
                    provider="DEMO",
                    source_record_id=f"sleep:{key}",
                    duration_seconds=10800,
                    awake_seconds=0,
                )
                for key in ("p", "q")
            ]
            await add_projections(sessions, rows, reverse)
            async with sessions() as session:
                result = await selected_build_context().build(session, DAY, "UTC")
        sleep = result.sleep.model_dump(mode="json")

        def owner(item, _owners=owners):
            [found] = {
                key
                for uuid, key in _owners.items()
                for ref in item["evidence"]["ids"]
                if uuid in ref
            }
            return found

        same(
            [[["p", "main", 10800.0], ["q", "additional", 10800.0]], 10800.0],
            [
                [[owner(item), item["role"], item["value"]] for item in sleep["sessions"]],
                result.selected["sleep_seconds"].value,
            ],
            f"DEMO identical sessions, rank {'reverse' if reverse else 'forward'}",
        )


def _origin_owner(origin) -> list:
    """An origin resolved to its logical provenance: table, record (point) and raw version.
    The local identifier and the witness that embeds it are left out; a projection's
    version is its own witness, so it resolves to "local"."""
    local = origin.version == origin.witness
    return [origin.table, origin.record, "local" if local else origin.version]


def resolved_books(books) -> list:
    """Every sealed stream's members in book order, each with its term key's owner, field,
    method and ordinal and its ordered contributors, resolved to logical provenance."""
    image = []
    for book in books:
        streams = []
        for key, admission in book.streams.items():
            streams.append(
                [
                    [str(key.day), key.provider, key.metric, key.source, key.definition],
                    [
                        [
                            member.family,
                            member.key.field,
                            member.key.method,
                            member.key.ordinal,
                            _origin_owner(member.key.origin),
                            [_origin_owner(origin) for origin in member.origins],
                        ]
                        for member in admission.members
                    ],
                ]
            )
        image.append(sorted(streams, key=wire))
    return image


async def sealed_owner_image(
    sessions, fixture: str, reverse_rank: bool, reverse_load: bool = False
) -> list:
    """Load the fixture under one UUID rank, build its selected days, then read them through
    the verified sealed window; every book sealed on the way, resolved."""
    from support.daily_replay_archive import _ties, primary_flips

    from app.services.interpretation.interpretation_series import (
        ScientificScope,
        scientific_range,
    )
    from app.services.readers import daily_admission

    archive = {
        "mixture": lambda: invented("mixture"),
        "ties": lambda: Archive({}, _ties(), {}, (day(6),)),
        "primaries": lambda: Archive({}, primary_flips(), {}, (day(7),)),
    }[fixture]()
    request = _read(archive)
    first, last = archive.days[0], archive.days[-1]
    books: list = []
    seal = daily_admission.AdmissionBuilder.seal

    def capture(self):
        book = seal(self)
        books.append(book)
        return book

    with time_machine.travel(SNAPSHOT, tick=False):
        await load_archive(
            sessions,
            archive,
            Replay(fixture, reverse_rank=reverse_rank, reverse_load=reverse_load),
            choices=False,
        )
        async with sessions.begin() as session:
            await derived.register_range(session, first, last, ZONE, context=request.context)
        await derived.build_range(sessions, first, last, ZONE, context=request.context)
        with patch.object(daily_admission.AdmissionBuilder, "seal", capture):
            async with sessions() as session:
                await scientific_range(
                    session,
                    first,
                    last,
                    ZONE,
                    context=request.context,
                    scope=ScientificScope(sleep_choice_inputs=True),
                )
    return resolved_books(books)


@pytest.mark.parametrize("fixture", ("ties", "primaries", "mixture"))
async def test_sealed_owners_follow_logical_provenance(fixture):
    """The same raw data under opposite UUID ranks and under reversed load (raw ID order):
    every sealed term key, aggregate primary and ordered contributor list, resolved to
    (table, record, raw version), is identical."""
    images = {}
    for reverse_rank, reverse_load in ((False, False), (True, False), (False, True)):
        async with _sqlite_sessions() as sessions:
            images[reverse_rank, reverse_load] = await sealed_owner_image(
                sessions, fixture, reverse_rank, reverse_load
            )
    assert images[False, False], "no sealed book observed"
    same(images[False, False], images[True, False], f"{fixture} sealed owners, reverse rank")
    same(images[False, False], images[False, True], f"{fixture} sealed owners, reverse load")


async def check_resighted_summary_expires_a_narrowed_cursor_once(sessions) -> None:
    """F's sighting expiry against E1's cursor binding, on an ordinary archive: a default
    relationship read narrowed to spo2 binds the window's unrelated accounting with each
    day's revision (E1, A4); an unrelated Google resting summary seen again, unchanged but
    later, expires its day for the selected reader (F) and so moves that revision. The old
    cursor expires once; a fresh cursor then resumes every time (never stale for ever), and
    the day's daily read is answered with its values (never retried without end)."""
    from derived_records import DAY, T0, store
    from derived_records import summary as daily
    from interpretation_records import call

    oxygen, resting = "daily-oxygen-saturation", "daily-resting-heart-rate"
    rest = daily(resting, "r0", day=DAY, beatsPerMinute=60)
    args = dict(metric="spo2", other_metric="spo2", lags=[0, 1], limit=1, lookback_days=14)
    with time_machine.travel(T0 + timedelta(days=2), tick=False):
        await store(
            sessions,
            oxygen,
            *(
                daily(oxygen, f"o{n}", day=DAY - timedelta(days=n), averagePercentage=95 + n % 3)
                for n in range(4)
            ),
        )
        await store(sessions, resting, rest)
        cursor = (await call(sessions, "relationship", **args))["next_cursor"]
        assert cursor
        resumed = await call(sessions, "relationship", cursor=cursor, **args)
        assert resumed.get("summary_offset") == 1, resumed
    with time_machine.travel(T0 + timedelta(days=3), tick=False):
        await store(sessions, resting, rest)  # seen again, unchanged, a day later
        expired = await call(sessions, "relationship", cursor=cursor, **args)
        assert expired.get("code") == "stale_cursor", expired
        fresh = (await call(sessions, "relationship", **args))["next_cursor"]
        for _ in range(3):
            again = await call(sessions, "relationship", cursor=fresh, **args)
            assert again.get("summary_offset") == 1, again
        [row] = (await call(sessions, "daily"))["days"]
        same(
            [str(DAY), 60.0, 95.0],
            [row["date"], row["resting_bpm"], row["spo2"]],
            "the re-sighted day's daily read",
        )


async def test_resighted_summary_expires_a_narrowed_cursor_once():
    async with _sqlite_sessions() as sessions:
        await check_resighted_summary_expires_a_narrowed_cursor_once(sessions)


def _export_steps(*counts_at: tuple[int, int]) -> list:
    """One-minute Apple Export StepCount records on 29 Sep: (count, hour)."""
    from apple_norm_records import quantity
    from support.daily_replay_archive import _copy_export

    return _copy_export(
        *(
            quantity("StepCount", count, "count", at(0, hour), at(0, hour) + timedelta(minutes=1))
            for count, hour in counts_at
        )
    )


async def _apple_write(sessions, records: list) -> None:
    """The Apple ingestion path itself: raw archive, then normalized projections."""
    async with sessions.begin() as session:
        await apple_archive.write_records(session, records, now=SNAPSHOT)
    async with sessions.begin() as session:
        await apple_normalize.normalize_records(session, records)


async def _daily_steps(sessions) -> object:
    from app.services.umay.codex_health import read_health

    answer = await read_health(
        sessions,
        {"action": "daily", "start_date": str(day(0)), "end_date": str(day(0)), "timezone": "UTC"},
        settings=settings(),
    )
    [row] = answer["days"]
    return row["steps"]


async def check_apple_steps_with_a_null_source_record(sessions, path: str) -> None:
    """A projection whose nullable source_record_id is NULL, and a package rebuild's restored
    sole row (no raw record, no source ID): the daily read still sums 10 + 11 = 21 steps,
    as before the change, instead of comparing None with a string."""
    with time_machine.travel(SNAPSHOT, tick=False):
        if path == "null-projection":
            await _apple_write(sessions, _export_steps((10, 3), (11, 4)))
            same(21.0, await _daily_steps(sessions), "both projections, both source IDs")
            async with sessions.begin() as session:
                await session.execute(
                    update(Steps).where(Steps.count == 10).values(source_record_id=None)
                )
        else:
            from test_package_rebuild import OPTIONS, _package
            from test_package_rebuild_guards import _restore_sole, _sole_row

            from app.cli.package_rebuild import quarantine_marks, rebuild_core

            await _sole_row(sessions, "APPLE")
            proofs, lines = await _package(sessions, derived=False)
            await _restore_sole(sessions, ["synthetic/steps/future"])
            report = await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
            assert report.raw.kept_rows.get("steps", 0) >= 0
            await _apple_write(sessions, _export_steps((11, 4)))
        same(21.0, await _daily_steps(sessions), f"{path}: the daily steps")


async def test_apple_steps_with_a_null_source_record(sessions):
    # The package rebuild's restored row: tests/test_package_rebuild_guards.py.
    await check_apple_steps_with_a_null_source_record(sessions, "null-projection")


async def check_apple_step_owner_by_point(sessions, source: str | None, reverse: bool) -> None:
    """Two Apple step projections with distinct points ...p and ...q, no raw record, and equal
    (or missing) source IDs; their UUID ranks swapped. The day's sealed primary is the point
    that sorts first, p, under either rank (resolved by row identity to its point, not by the
    owner triple, which cannot tell the two apart)."""
    from app.services.readers import daily_admission

    rows = [
        Steps(
            id=UUID(int=1 if (key == "p") != reverse else 2),
            google_data_point_id=f"synthetic/steps/tie-{key}",
            provider="APPLE",
            source_record_id=source,
            start_time=at(0, hour),
            end_time=at(0, hour) + timedelta(minutes=1),
            count=Decimal(count),
        )
        for key, hour, count in (("p", 3, 10), ("q", 4, 11))
    ]
    async with sessions.begin() as session:
        session.add_all(rows)
    points = {str(row.id): row.google_data_point_id for row in rows}
    books: list = []
    seal = daily_admission.AdmissionBuilder.seal

    def capture(self):
        book = seal(self)
        books.append(book)
        return book

    request = _read(Archive({}, [], {}, (day(0),)))
    with time_machine.travel(SNAPSHOT, tick=False):
        from app.services.interpretation.interpretation_series import (
            ScientificScope,
            scientific_range,
        )

        async with sessions.begin() as session:
            await derived.register_range(session, day(0), day(0), ZONE, context=request.context)
        await derived.build_range(sessions, day(0), day(0), ZONE, context=request.context)
        with patch.object(daily_admission.AdmissionBuilder, "seal", capture):
            async with sessions() as session:
                await scientific_range(
                    session,
                    day(0),
                    day(0),
                    ZONE,
                    context=request.context,
                    scope=ScientificScope(metrics=("steps",)),
                )
    owners = {
        points.get(member.key.origin.identifier)
        for book in books
        for key, admission in book.streams.items()
        if key.provider == "APPLE" and key.metric == "steps"
        for member in admission.members
        if member.family == "summary"
    }
    same(["synthetic/steps/tie-p"], sorted(map(str, owners)), f"Apple step primary, {source}")


@pytest.mark.parametrize("source", (None, "export:StepCount:z"))
@pytest.mark.parametrize("reverse", (False, True))
async def test_apple_step_owner_by_point(sessions, source, reverse):
    await check_apple_step_owner_by_point(sessions, source, reverse)


DEMO_DISTINCT = (("p", 10800), ("q", 14400))


async def check_demo_distinct_order(sessions, reverse: bool) -> None:
    """Two DEMO sleep records over the same interval with different durations (sleep:p
    10800 s, sleep:q 14400 s, awake 0). Expected from the fixture alone, under either UUID
    rank: published in logical record order (p then q), q main by the duration rule, and
    the selected cell 10800 s: the overlap takes the least asleep fraction once,
    min(10800/14400, 14400/14400) × 14400 s. Checked on the stored card's builder and on
    the public selected sleep read."""
    from support.daily_validity_sleep import DAY, add_projections, clock, projection

    from app.services.umay.codex_health import read_health

    rows = [
        projection(
            key,
            clock("01:00:00"),
            clock("05:00:00"),
            provider="DEMO",
            source_record_id=f"sleep:{key}",
            duration_seconds=seconds,
            awake_seconds=0,
        )
        for key, seconds in DEMO_DISTINCT
    ]
    await add_projections(sessions, rows, reverse)
    expected = [[10800.0, "additional"], [14400.0, "main"]]
    async with sessions() as session:
        result = await selected_build_context().build(session, DAY, "UTC")
    card = result.sleep.model_dump(mode="json")
    same(
        [expected, "rule", 10800.0],
        [
            [[item["value"], item["role"]] for item in card["sessions"]],
            card["main_by"],
            result.selected["sleep_seconds"].value,
        ],
        f"DEMO distinct sessions, card, rank {'reverse' if reverse else 'forward'}",
    )
    answer = await read_health(
        sessions,
        {
            "action": "sleep",
            "basis": "selected",
            "start_date": str(DAY),
            "end_date": str(DAY),
            "timezone": "UTC",
        },
    )
    [summary] = answer["summaries"]
    same(
        expected,
        [[item["asleep_seconds"], item["role"]] for item in summary["sessions"]],
        f"DEMO distinct sessions, public read, rank {'reverse' if reverse else 'forward'}",
    )


@pytest.mark.parametrize("reverse", (False, True))
async def test_demo_distinct_sessions_keep_logical_order(reverse):
    async with _sqlite_sessions() as sessions:
        await check_demo_distinct_order(sessions, reverse)


async def test_google_read_pairing_rejects_exchanged_evidence():
    """Two Google step sources whose trace evidence is exchanged: the old per-read dictionaries
    compared narrow against wide (both exchanged) and passed; the pairing fails."""
    steps_kind = invented("mixture").google["steps"]
    records = [
        body
        for body in steps_kind
        if body["name"] in ("synthetic/steps/2026-09-29", "synthetic/steps/loser")
    ]
    archive = Archive({"steps": records}, [], {}, (day(0),))
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(sessions, archive, Replay("pairing"), choices=False)
        read = google_daily_readers.daily_values

        async def exchanged(session, window, end, zone, sources, trace=None):
            reads = await read(session, window, end, zone, sources, trace)
            if trace is not None:
                fitbit, phone = (day(0), "steps", "FITBIT"), (day(0), "steps", "HEALTH_KIT")
                trace.scalars[fitbit], trace.scalars[phone] = (
                    trace.scalars[phone],
                    trace.scalars[fitbit],
                )
            return reads

        async with sessions() as session:
            entries = (await _provider_trace(session, (day(0),), "GOOGLE"))[0][1]
            check_google_pairing(entries, archive)
            with patch.object(google_daily_readers, "daily_values", exchanged):
                narrow = await _provider_trace(session, (day(0),), "GOOGLE")
                wide = await _provider_trace(session, (day(0),), "GOOGLE")
        same(narrow, wide, "the old comparison of the exchanged reads")
        with pytest.raises(ReplayMismatch, match="read and trace pairing"):
            check_google_pairing(narrow[0][1], archive)


async def test_step_chart_names_its_winner():
    """The 24-hour chart is bound to its winning channel: a winner relabelled with the same
    chart passed the old per-hour value list and fails the chart tuples."""
    from support.daily_replay_archive import _apple_literals

    archive = Archive({}, _apple_literals(), {}, tuple(day(i) for i in (8, 9, 10, 11)))
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(sessions, archive, Replay("chart"), choices=False)
        await _step_chart(sessions, "mixture")
        winners = apple_steps._daily_bucket_winners

        def relabel(terms, counts, daily):
            return {
                civil: (total, "hae" if channel == "export" else channel, chart)
                for civil, (total, channel, chart) in winners(terms, counts, daily).items()
            }

        with patch.object(apple_steps, "_daily_bucket_winners", relabel):
            async with sessions() as session:
                zone = ZoneInfo(ZONE)
                _, hours = await apple_readers.daily_values(
                    session, daily_window(day(11), 1, zone), zone, ("steps",)
                )
            # The old check: the per-hour values alone are unchanged.
            assert [{11: 0.3}.get(hour) for hour in range(24)] == hours
            with pytest.raises(ReplayMismatch, match="Apple step chart 2026-10-10"):
                await _step_chart(sessions, "mixture")


@pytest.mark.parametrize("reverse_load", (False, True))
async def test_daily_replay_apple_revision_from_empty_projection(reverse_load):
    await _check_apple_revision(reverse_load)


async def _check_apple_revision(reverse_load: bool) -> None:
    """Raw IDs 1 then 2, the Revised band's 3 Oct midnight point, channel, kind, key, digest and
    quantity 12 then 37; one rebuilt projection on that point with count 37; then the day
    (3 Oct, the point's newest raw reference, 37.0)."""
    from app.core.providers import apple_record_key

    revisions = apple_step_revisions()
    archive = Archive({}, revisions, {}, (day(3),))
    options = Replay("mixture", reverse_load=reverse_load, batch=1)
    zone = ZoneInfo(ZONE)
    fixture = [
        [identifier, record.channel, record.kind, record.key, record.digest, qty]
        for identifier, (record, qty) in enumerate(zip(revisions, (12, 37), strict=True), 1)
    ]
    first, newest = revisions
    assert first.key == newest.key and first.source_name == newest.source_name == "Revised band"
    assert newest.start == at(3)
    point = apple_record_key(newest.channel, newest.kind, newest.key)
    async with _sqlite_sessions() as sessions:
        await write_apple_history(sessions, archive, options)
        history = await retained_history(sessions)
        same(
            fixture,
            [
                [row[0], row[1], row[2], row[3], row[5], row[4]["point"]["qty"]]
                for row in history["apple_raw_records"]
            ],
            "Apple revision history tuples",
        )
        async with sessions() as session:
            assert list(await session.scalars(select(Steps.id))) == []
        rebuilt = await apple_normalize.rebuild_values(sessions, batch=options.batch)
        assert rebuilt.inserted == 1 and rebuilt.updated == 0
        async with sessions() as session:
            projected = list(
                await session.execute(
                    select(Steps.id, Steps.google_data_point_id, Steps.count, Steps.start_time)
                )
            )
            same(
                [[point, 37, _instant(at(3))]],
                [[key, int(count), _instant(as_utc(start))] for _, key, count, start in projected],
                "the rebuilt projection of the newest revision",
            )
            [(projection, *_)] = projected
            trace = ArchiveTrace()
            totals, _ = await apple_steps.step_days(
                session, daily_window(day(3), 1, zone), zone, trace=trace
            )
        # Two raw versions of one key name no single raw version: the count's witness is the
        # rebuilt projection's own; the HAE metadata join names the newest version (raw 2).
        witness, metadata = trace.scalars[day(3), "steps", "HEALTH_KIT"].ids
        same(
            [
                str(day(3)),
                f"projection.apple.steps.{projection}",
                f"raw.apple.2.{newest.digest}",
                37.0,
            ],
            [str(day(3)), witness.rsplit(".", 1)[0], metadata, totals[day(3)]],
            "newest Apple revision in the empty projection",
        )
        same(history, await retained_history(sessions), "Apple history after empty rebuild")


async def test_apple_revision_tuples_reject_a_moved_point():
    """The rebuilt projection written under another point: the old quantity list, insert count
    and day total all held; the revision tuples fail."""
    writer = apple_normalize.write_rows

    async def moved(session, model, rows):
        if model is Steps:
            rows = [
                {**row, "google_data_point_id": row["google_data_point_id"] + ":moved"}
                for row in rows
            ]
        return await writer(session, model, rows)

    with patch.object(apple_normalize, "write_rows", moved):
        with pytest.raises(ReplayMismatch, match="the rebuilt projection of the newest revision"):
            await _check_apple_revision(False)
        archive = Archive({}, apple_step_revisions(), {}, (day(3),))
        options = Replay("mixture", batch=1)
        zone = ZoneInfo(ZONE)
        async with _sqlite_sessions() as sessions:
            await write_apple_history(sessions, archive, options)
            history = await retained_history(sessions)
            rebuilt = await apple_normalize.rebuild_values(sessions, batch=1)
            async with sessions() as session:
                totals, _ = await apple_steps.step_days(
                    session, daily_window(day(3), 1, zone), zone
                )
        # The old check.
        assert [row[4]["point"]["qty"] for row in history["apple_raw_records"]] == [12, 37]
        assert rebuilt.inserted == 1 and totals[day(3)] == 37.0


async def test_daily_replay_apple_scalar_admission_order_and_budget_edge():
    async with _sqlite_sessions() as sessions:
        archive = invented("mixture")
        with time_machine.travel(SNAPSHOT, tick=False):
            ranks = await load_archive(sessions, archive, Replay("mixture"))
        history = await retained_history(sessions)
        membership = _fixture_membership(archive, history, ranks)[day(0)]
        sizes = await _expected_charges(sessions)
        metrics = ("resting_bpm", "hrv_ms", "spo2")
        keys = [
            key
            for key, scopes in membership.charges.items()
            if any(f"apple.{metric}" in scopes for metric in metrics)
        ]
        assert len(keys) == 6
        exact_bytes = sum(sizes[key] for key in keys)
        zone = ZoneInfo(ZONE)
        window = daily_window(day(0), 1, zone)
        calendar = CalendarRead(day(0), zone, DashboardSources(metrics=metrics))
        visit = []
        original = apple_readers._preflight_scalar
        metrics_by_table = {table: metric for metric, table in _METRIC_TABLE.items()}

        async def record(session, window, budget, model, column):
            visit.append(metrics_by_table[model.__tablename__])
            await original(session, window, budget, model, column)

        async with sessions() as session:
            budget = DailyInputBudget(6, exact_bytes)
            with patch.object(apple_readers, "_preflight_scalar", record):
                await apple_readers.preflight_daily(session, window, calendar, budget)
            same(metrics, visit, "site 20 Apple scalar admission visit order")
            assert (len(budget.inputs), budget.size) == (6, exact_bytes)
            for smaller in (DailyInputBudget(5, exact_bytes), DailyInputBudget(6, exact_bytes - 1)):
                with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
                    await apple_readers.preflight_daily(session, window, calendar, smaller)


@pytest.mark.parametrize("operand", ("minutes", "stages"))
def test_daily_replay_sleep_parser_precision(operand):
    from decimal import Decimal, localcontext

    from app.parsers.sleep import sleep_minutes_seconds, sleep_stages

    with localcontext() as context:
        context.prec = 60
        if operand == "minutes":
            expected = Decimal("7.407407340740740734074074073460")
            actual = sleep_minutes_seconds("0.123456789012345678901234567891")
        else:
            expected = Decimal("1.0000000000000000000000000008")
            stages = [{"stage": "awake", "duration": value} for value in ("1s", "4e-28s", "4e-28s")]
            actual = sleep_stages({"stages": stages})["awake"]
    same(
        format(expected, "f").rstrip("0"),
        format(actual, "f").rstrip("0"),
        f"site 08 bounded {operand} arithmetic",
    )


async def test_daily_replay_garmin_session_reconstruction():
    zone = ZoneInfo(ZONE)
    archive = invented("mixture")
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(
                sessions, replace(archive, google={}, apple=[]), Replay("mixture"), choices=False
            )
        async with sessions() as session:
            trace = ArchiveTrace()
            await garmin_readers.read_daily_values(
                session,
                day(2),
                day(2),
                zone,
                garmin_readers.DailyReading(("sleep_seconds",), "GARMIN", trace),
            )
        [item] = trace.sleeps[day(2), "GARMIN"]
        same(10800.0, item.value, "site 09 exact Garmin session reconstruction")


async def test_daily_replay_apple_timed_step_chart():
    zone = ZoneInfo(ZONE)
    archive = invented("mixture")
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(
                sessions, replace(archive, google={}, garmin={}), Replay("mixture"), choices=False
            )
        await _step_chart(sessions, "mixture")
        async with sessions() as session:
            totals, _ = await apple_steps.step_days(session, daily_window(day(8), 1, zone), zone)
        same(2.0, totals[day(8)], "site 16 split step total")


async def test_daily_replay_apple_scalar_read_order():
    async with _sqlite_sessions() as sessions:
        metrics = ("resting_bpm", "hrv_ms", "spo2")
        zone = ZoneInfo(ZONE)
        visit = []
        original = apple_readers._samples
        metrics_by_table = {table: metric for metric, table in _METRIC_TABLE.items()}

        async def record(session, model, column, span, **options):
            visit.append(metrics_by_table[model.__tablename__])
            return await original(session, model, column, span, **options)

        async with sessions() as session, session.begin():
            with patch.object(apple_readers, "_samples", record):
                await apple_readers.daily_values(
                    session, daily_window(day(0), 1, zone), zone, metrics
                )
        same(metrics, visit, "site 20 Apple scalar read visit order")


def test_daily_replay_input_index_order():
    budget = DailyInputBudget(2, 8)
    budget.add("steps", "z", 3)
    budget.add("sleep_sessions", "a", 5)
    same(
        [("sleep_sessions", "a", 5, []), ("steps", "z", 3, [])],
        budget.member_rows(),
        "site 20 input index order",
    )


async def test_daily_replay_apple_summary_start_before_point():
    from support.daily_validity_sleep import add_projections, projection

    midnight = datetime.combine(day(0), datetime.min.time(), UTC)
    start, later, end = [midnight + timedelta(seconds=n) for n in (1, 2, 10)]
    rows = [
        projection("z", start, end, source_record_id="hae:n:night", duration_seconds=9),
        projection("a", later, end, source_record_id="hae:n:night", duration_seconds=8),
    ]
    async with _sqlite_sessions() as sessions:
        await add_projections(sessions, rows, reverse=False)
        async with sessions() as session:
            trace = ArchiveTrace()
            await apple_sleep.sleep_days(
                session, midnight, midnight + timedelta(days=1), ZoneInfo(ZONE), trace=trace
            )
    [items] = trace.sleeps.values()
    same([9.0, 8.0], [item.value for item in items], "site 03 start outranks Apple point")


async def test_daily_replay_garmin_equal_starts():
    from support.daily_validity_sleep import add_projections, projection

    midnight = datetime.combine(day(0), datetime.min.time(), UTC)
    start, end = midnight + timedelta(seconds=1), midnight + timedelta(seconds=10)
    rows = [
        projection(
            key,
            start,
            end,
            provider="GARMIN",
            source_record_id=f"sleep:{key}",
            duration_seconds=value,
            awake_seconds=0,
        )
        for key, value in (("z", 8), ("a", 9))
    ]
    async with _sqlite_sessions() as sessions:
        await add_projections(sessions, rows, reverse=True)
        async with sessions() as session:
            trace = ArchiveTrace()
            await garmin_readers.read_daily_values(
                session,
                day(0),
                day(0),
                ZoneInfo(ZONE),
                garmin_readers.DailyReading(("sleep_seconds",), "GARMIN", trace),
            )
    [items] = trace.sleeps.values()
    same([9.0, 8.0], [item.value for item in items], "site 07 Garmin source outranks UUID")


def test_daily_replay_equal_rank_reversed_input():
    from app.services.dashboard_views.sleep_sessions import SleepItem, assign_roles

    start = datetime.combine(day(0), datetime.min.time(), UTC)
    alpha = SleepItem(
        "same",
        "APPLE",
        "HEALTH_KIT",
        start,
        start + timedelta(hours=3),
        10800.0,
        (),
        "fixture",
        ("z",),
        identity=("Alpha",),
    )
    beta = replace(alpha, evidence_ids=("a",), identity=("Beta",))
    for items in ((alpha, beta), (beta, alpha)):
        roles = assign_roles(items, None)
        assert roles.main is not None
        same(alpha.identity, roles.main.identity, "site 10 stable identity outranks input")


@pytest.mark.parametrize("case", ("conflict", "difference"))
def test_daily_replay_timeline_independent_totals(case):
    from support.daily_validity_sleep import projection
    from test_daily_determinism_site_map import public_sleep

    start = datetime.combine(day(0), datetime.min.time(), UTC)
    middle, end = start + timedelta(milliseconds=100), start + timedelta(milliseconds=300)
    stages = [
        {"stage": "deep", "startTime": left.isoformat(), "endTime": right.isoformat()}
        for left, right in ((start, middle), (middle, end))
    ]
    if case == "conflict":
        stages.append({"stage": "rem", "startTime": start.isoformat(), "endTime": end.isoformat()})
    _, result = public_sleep([(projection("timeline", start, end), {"stages": stages})])
    if case == "conflict":
        same(0.3, result["conflict_seconds"], "site 11 exact positive conflict")
    else:
        same(
            {"deep": 0.0},
            result["stage_total_differences_seconds"],
            "site 11 exact supplied difference",
        )


async def test_daily_replay_incomplete_by_one_microsecond():
    from derived_records import T0, steps, store
    from interpretation_records import call

    async with _sqlite_sessions() as sessions:
        start = T0 + timedelta(microseconds=1)
        await store(sessions, "steps", steps("short", 1, start, T0 + timedelta(days=1)))
        [baseline] = (await call(sessions, "baseline", metric="steps"))["summaries"]
    same(
        True,
        "incomplete_interval_coverage" in baseline["reason_codes"],
        "site 21 one microsecond short",
    )


async def test_daily_replay_stage_query_ends_before_uuid():
    stop = datetime.combine(day(1), datetime.min.time(), UTC)
    order = []
    async with _sqlite_sessions() as sessions:
        async with sessions() as session:
            original = session.stream

            async def record(query, *args, **kwargs):
                order.append([getattr(term, "key", None) for term in query._order_by_clauses])
                return await original(query, *args, **kwargs)

            with patch.object(session, "stream", record):
                assert [item async for item in apple_sleep.sleep_sessions(session, stop)] == []
    same(["start_time", "end_time"], order[0][:2], "site 01 stage query endpoint order")


def test_daily_replay_apple_summary_two_parts():
    from app.services.providers.apple_normalize_values import night_total

    parts = {"core": "10799.9994999999999999999999998", "deep": "0.0000000000000000000000001"}
    total = night_total(parts, "s")
    assert total is not None
    same(
        "10799.9994999999999999999999999",
        format(total, "f").rstrip("0"),
        "site 04 two-part Apple total",
    )


def test_daily_replay_touching_sleep_intervals():
    start = datetime.combine(day(0), datetime.min.time(), UTC)
    middle, stop = start + timedelta(seconds=3), start + timedelta(seconds=5)
    result = apple_sleep.largest_disjoint_total([(start, middle, 3), (middle, stop, 2)], zero=0)
    same(5, result, "site 05 touching sleep intervals are disjoint")


def test_daily_replay_export_priority_after_earlier_channel():
    from fractions import Fraction

    from app.apple.records import EXPORT

    civil = day(0)
    daily: apple_steps.DayTotals = {
        (civil, "archive"): {("invented", None): Fraction(3, 10)},
        (civil, EXPORT): {("invented", None): Fraction(3, 10)},
    }
    winners = apple_steps._daily_bucket_winners({}, {}, daily)
    same(EXPORT, winners[civil][1], "site 18 Export wins an exact channel tie")


def test_daily_replay_positive_intraday_conflict():
    from fractions import Fraction

    from app.services.interpretation.interpretation_cells import CellPlan, IntradayBudget
    from app.services.interpretation.interpretation_intraday import _step_cells

    start = datetime.combine(day(0), datetime.min.time(), UTC)
    middle, stop = start + timedelta(milliseconds=100), start + timedelta(milliseconds=300)
    plan = CellPlan(start, stop, IntradayBudget(max_summaries=1))
    plan.add_span(start, stop, Fraction(1))
    plan.add_span(start, middle, Fraction(2))
    plan.add_span(middle, stop, Fraction(2))
    _, duration, supported, conflict, gap, mean = _step_cells(plan, start, stop)
    same(
        [0.3, 0.0, 0.3, 0.0, None],
        [duration, supported, conflict, gap, mean],
        "site 23 exact positive intraday conflict",
    )


async def test_daily_replay_prior_choices():
    archive = invented("mixture")
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(sessions, archive, Replay("mixture"), choices=False)
            await _prior_choice_states(sessions, _read(archive))


async def test_daily_replay_google_sleep_reconstruction():
    from app.services.interpretation.canonical_daily import canonical_day

    archive = invented("mixture")
    points = [
        p
        for p in archive.google["sleep"]
        if p["sleep"]["interval"]["endTime"].startswith(str(day(1)))
    ]
    assert len(points) == 2
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(
                sessions,
                Archive({"sleep": points}, [], {}, (day(1),)),
                Replay("mixture"),
                choices=False,
            )
        async with sessions() as session:
            result = await canonical_day(session, day(1), ZONE)
    [fitbit] = [row for row in result["streams"] if row["source_metadata"]["platform"] == "FITBIT"]
    same(
        [10800.0, [10800.0]],
        [fitbit["value"], [observation["value"] for observation in fitbit["observations"]]],
        "site 09 exact Google sleep observation",
    )


async def test_daily_replay_apple_undivided_step_fold():
    archive = invented("mixture")
    async with _sqlite_sessions() as sessions:
        with time_machine.travel(SNAPSHOT, tick=False):
            await load_archive(
                sessions, replace(archive, google={}, garmin={}), Replay("mixture"), choices=False
            )
        await _step_fold_order(sessions)


if __name__ == "__main__":
    clone = sys.argv[3] if len(sys.argv) > 3 else None
    options = Replay(**json.loads(sys.argv[1]))
    print(wire(asyncio.run(_child(options, sys.argv[2] or None, clone))).decode())
