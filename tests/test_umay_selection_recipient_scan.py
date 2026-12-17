"""P07/P08 recipient-side scan: does ANY field of ANY Umay reply still depend on a hidden value
in a way that needs no key? (invented values only)

Two archives differ only in hidden values: the omitted Garmin account member, an Apple file
reference the archive page strips, and a FIT device serial the archive page keys. Each is read
through every Umay action under two UI tokens and in tokenless loopback development with two
process keys. A field whose value is the same under every key (so a recipient can compute it
without one) but differs between the two archives is a function of the hidden value alone,
which is exactly what lets a recipient test guesses. The scan is generic: it does not know the
field names; the expected list of such fields is empty.

A string that changes with the key is also checked segment by segment (split at ``.``, ``:``,
``/`` and spaces): a segment that stays the same under both keys yet differs between the two
archives is flagged too, so a value keyed in one part and plain in another cannot hide.

Limits: only the Garmin account member, an Apple file reference and a FIT serial
vary between the two archives. Plugin private kind and channel labels, a Google data source's
history (a renamed device; see the documents on ``synthetic:v2s:`` ids), FIT manufacturer and
product, and values that appear only in real exports are not varied."""

import os
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import fit_factory
import pytest
from apple_norm_records import PHONE as APPLE_PHONE
from apple_norm_records import quantity
from apple_norm_records import sleep as apple_sleep
from derived_records import BAND, DAY, T0, store, summary
from derived_records import sleep as google_sleep
from derived_records import steps as google_steps
from garmin_records import daily_steps, daily_summary, heart_rate, hrv_summary, store_page
from interpretation_records import exercise
from sqlalchemy import URL, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support import pg_backend
from support.selection_recipient import (
    ACCOUNT_MEMBER,
    DIRECT,
    HEX64,
    archive_bodies,
    around,
    garmin_guess,
    keyed_settings,
    search,
)
from test_apple_readers import ingest
from test_garmin_normalize import garmin_activity
from test_provider_scope import seed_persisted_plugin
from test_umay_selection_witness import garmin_sleep, seed_legacy_garmin_sleeps

from app.core.config import Settings
from app.core.plugin_evidence_codec import evidence_for
from app.db.base import Base
from app.models.apple import AppleRawRecord
from app.models.derived import DerivedDay
from app.models.garmin import GarminRawRecord
from app.models.health import RestingHeartRate
from app.models.manual import ManualMeasurement, ManualWorkout
from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from app.services.interpretation import health_interpretation
from app.services.providers.demo_archive import load_sample
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.garmin_normalize import normalize_window
from app.services.umay import archive_cursor
from app.services.umay.codex_health import read_health
from app.services.umay.selection_witness import SUMMARY_KINDS

pytestmark = pytest.mark.timeout(600)

FIT_DAY = fit_factory.START.date()
FIRST = DAY - timedelta(days=19)
BAND_SOURCE = "kaynak-" + payload_hash(BAND)


@dataclass(frozen=True)
class Hidden:
    account: int
    path: str
    serial: int


HIDDEN = (
    Hidden(111_111_111, "workout-routes/route_0700.gpx", 4242),
    # Different lengths on purpose: a length channel shows up as a flagged field.
    Hidden(2_222_222_222, "workout-routes/morning-run/route_1900-long.gpx", 4_242_424),
)


def window(first, last, **extra):
    return {"start_date": str(first), "end_date": str(last), "timezone": "UTC", **extra}


def requests() -> dict[str, dict]:
    """Every Umay read action, default and explicit bases, first pages with continuations."""
    recent = window(DAY - timedelta(days=2), DAY)
    metric = {"metric": "resting_bpm"}
    pair = metric | {"other_metric": "sleep_seconds"}
    found = {
        "daily": {"action": "daily", **recent},
        "daily-1": {"action": "daily", **window(DAY, DAY)},
        "daily-fit": {"action": "daily", **window(FIT_DAY, FIT_DAY)},
        "coverage": {"action": "coverage", **recent},
        "inventory": {"action": "inventory", **recent},
        "devices": {"action": "devices"},
        "context_journal": {"action": "context_journal", **recent},
        "sleep": {"action": "sleep", **recent},
        "sleep-selected": {"action": "sleep", "basis": "selected", **recent},
        "sleep-selected-page": {"action": "sleep", "basis": "selected", "limit": 1, **recent},
        "intraday-heart": {"action": "intraday", "data_type": "heart-rate", **recent},
        "intraday-steps": {"action": "intraday", "data_type": "steps", **recent},
        "intraday-fit": {
            "action": "intraday",
            "data_type": "heart-rate",
            **window(FIT_DAY, FIT_DAY),
        },
        "sessions": {"action": "sessions", **window(FIT_DAY, FIT_DAY)},
        # Round 3, B2: overlapping sessions of two sources and a manual workout; the filter and the
        # page leave neighbours out whose records still appear in overlaps[].
        "sessions-day": {"action": "sessions", **window(DAY, DAY)},
        "sessions-filtered": {"action": "sessions", "source": BAND_SOURCE, **window(DAY, DAY)},
        "sessions-page": {"action": "sessions", "limit": 1, **window(DAY, DAY)},
        "physiology": {"action": "physiology", **recent},
        "longitudinal": {"action": "longitudinal", **recent},
    }
    for action in ("baseline", "analyze"):
        found[action] = {"action": action, **metric, **recent}
        for basis in ("selected", "streams"):
            explicit = {"action": action, **metric, "basis": basis, "lookback_days": 14, **recent}
            found[f"{action}-{basis}"] = explicit
            found[f"{action}-{basis}-page"] = explicit | {"limit": 1}
    whole = window(FIRST, DAY)
    found["relationship"] = {"action": "relationship", **pair, **whole}
    for basis in ("selected", "streams"):
        found[f"relationship-{basis}"] = {"action": "relationship", **pair, "basis": basis, **whole}
    for provider in ("garmin", "apple", "google", "demo", "manual", "fit"):
        days = (FIT_DAY, FIT_DAY) if provider == "fit" else (FIRST, DAY)
        found[f"archive-{provider}"] = {
            "action": "records",
            "archive_protocol": "bounded/1",
            "provider": provider,
            "start_date": str(days[0]),
            "end_date": str(days[1]),
        }
    return found


@asynccontextmanager
async def second_archive(sessions) -> AsyncIterator[async_sessionmaker]:
    """A second, empty archive of the same backend as ``sessions``."""
    if pg_backend.BACKEND == "postgres":
        async with pg_backend.postgres_sessions() as factory:
            yield factory
        return
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=":memory:"))
    try:
        # The full schema (tables, views, triggers), built here rather than borrowed from a
        # conftest: in a mixed run the module name "conftest" can resolve to another one.
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _counter_bytes() -> Iterator[bytes]:
    number = 0
    while True:
        number += 1
        yield number.to_bytes(16, "big")


async def seed(sessions, hidden: Hidden, monkeypatch) -> None:
    """The same archive twice: random ids come from a counter while it is written.

    Varies what real archives vary: several samples per day and stream, multi-member Garmin and
    Apple streams, several devices on a day, superseded and quarantined versions, Garmin HRV,
    daily summary, steps and activities, manual, sample and plugin records."""
    counter = _counter_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(os, "urandom", lambda size: next(counter)[-size:].rjust(size, b"\0"))
        # Sample data loads only into an empty archive.
        async with sessions.begin() as session:
            moment = datetime(DAY.year, DAY.month, DAY.day, 20, tzinfo=UTC)
            await load_sample(session, ZoneInfo("UTC"), moment)
        await _seed_garmin(sessions, hidden)
        await _seed_apple(sessions, hidden)
        await _seed_google(sessions)
        async with sessions.begin() as session:
            await normalize_window(session, FIRST - timedelta(days=1), DAY + timedelta(days=1))
            start = datetime(DAY.year, DAY.month, DAY.day, 9, tzinfo=UTC)
            session.add(ManualMeasurement(metric="weight", value=70.5, measured_at=start))
            # A quarantined normalized value beside the selected one.
            session.add(
                RestingHeartRate(
                    provider="GARMIN",
                    google_data_point_id="synthetic-held",
                    source_record_id=f"resting-heart-rate:{DAY}",
                    timestamp=start,
                    bpm=61,
                    is_quarantined=True,
                )
            )
        # Legacy Garmin rows after normalization: a multi-member sleep stream (review B1).
        await seed_legacy_garmin_sleeps(sessions, hidden.account, DAY - timedelta(days=2))
        async with sessions.begin() as session:
            await import_fit_bytes(session, fit_factory.activity(serial=hidden.serial))
        await seed_persisted_plugin(sessions)


async def _seed_garmin(sessions, hidden: Hidden) -> None:
    member = {ACCOUNT_MEMBER: hidden.account}
    for n in range(20):
        day = DAY - timedelta(days=n)
        body = heart_rate(day) | member | {"restingHeartRate": 50 + n % 5}
        await store_page(sessions, "heart-rate", [body], T0 + timedelta(minutes=n))
        await store_page(
            sessions, "hrv-summaries", [hrv_summary(day) | member], T0 + timedelta(minutes=n)
        )
        summary_body = daily_summary(day, steps=6000 + n) | {"userProfilePk": hidden.account}
        await store_page(sessions, "daily-summaries", [summary_body], T0 + timedelta(minutes=n))
        await store_page(
            sessions,
            "steps",
            [daily_steps(day, steps=6100 + n) | member],
            T0 + timedelta(minutes=n),
        )
        if n < 2:
            await store_page(
                sessions,
                "sleep",
                [garmin_sleep(day, hidden.account)],
                T0 + timedelta(hours=1, minutes=n),
            )
    # A superseded heart-rate version on DAY: same day, a later page, another value.
    later = heart_rate(DAY) | member | {"restingHeartRate": 57}
    await store_page(sessions, "heart-rate", [later], T0 + timedelta(hours=5))
    activity_body = garmin_activity(7001, DAY) | {"ownerId": hidden.account}
    await store_page(sessions, "activities", [activity_body], T0 + timedelta(hours=6))


async def _seed_apple(sessions, hidden: Hidden) -> None:
    reference = [{"tag": "FileReference", "path": hidden.path, "valid": True}]
    records = []
    for n in range(3):
        day = DAY - timedelta(days=n)
        start = datetime(day.year, day.month, day.day, 9, tzinfo=UTC)
        # Several samples per day and two Apple devices; one sample holds a file reference.
        records += [
            quantity(
                "StepCount",
                321 + n,
                "count",
                start,
                start + timedelta(hours=1),
                children=reference if n == 0 else [],
            ),
            quantity(
                "StepCount", 500, "count", start + timedelta(hours=3), start + timedelta(hours=4)
            ),
            quantity(
                "StepCount",
                40,
                "count",
                start + timedelta(hours=5),
                start + timedelta(hours=6),
                source=APPLE_PHONE,
            ),
            apple_sleep("AsleepCore", start + timedelta(hours=4), start + timedelta(hours=5)),
            apple_sleep("AsleepREM", start + timedelta(hours=5), start + timedelta(hours=6)),
        ]
    await ingest(sessions, *records)


async def _seed_google(sessions) -> None:
    for n in range(20):
        day = DAY - timedelta(days=n)
        kind = "daily-resting-heart-rate"
        await store(sessions, kind, summary(kind, f"r{n}", day, beatsPerMinute=60 + n % 3))
    start = datetime(DAY.year, DAY.month, DAY.day, 6, tzinfo=UTC)
    phone = {"platform": "HEALTH_CONNECT", "device": {"formFactor": "PHONE"}}
    await store(
        sessions,
        "steps",
        google_steps("g1", 77, start),
        google_steps("g2", 88, start + timedelta(hours=1)),
        google_steps("g3", 12, start + timedelta(hours=2), source=phone),
    )
    await store(
        sessions,
        "sleep",
        google_sleep("g1", start - timedelta(hours=5), start - timedelta(hours=3)),
    )
    other = exercise("x2") | {"dataSource": {"platform": "HEALTH_CONNECT"}}
    await store(sessions, "exercise", exercise("x1"), other)
    async with sessions.begin() as session:
        session.add(
            ManualWorkout(
                start_time=T0 - timedelta(minutes=10),
                end_time=T0 + timedelta(minutes=20),
                exercise_type="walking",
            )
        )


MODES = ("token-1", "token-2", "development-1", "development-2")


def mode_settings(mode: str) -> Settings:
    if mode.startswith("token"):
        return keyed_settings(f"synthetic scan {mode}".encode())
    # Tokenless loopback development: one OS-random key per process; a new process, a new key.
    archive_cursor._development_material.cache_clear()
    return Settings(_env_file=None, app_env="test", healthos_sources="google,garmin,apple")


async def read_all(sessions, mode: str) -> dict[str, dict]:
    settings = mode_settings(mode)
    replies = {}
    for name, request in requests().items():
        reply = await read_health(sessions, request, settings=settings)
        replies[name] = reply
        if isinstance(reply, dict) and reply.get("next_cursor") and name.endswith("-page"):
            replies[name + "-2"] = await read_health(
                sessions, request | {"cursor": reply["next_cursor"]}, settings=settings
            )
    replies["sleep-selected-issue"] = await sleep_issue(sessions, settings)
    return replies


async def sleep_issue(sessions, settings: Settings) -> dict:
    """Round 4: a ``selected_sleep_issue`` summary. Garmin outranks the Google band and its
    sleep is cut by the input budget, so the main sleep is uncertain (the budget cut is
    injected, as in test_interpretation_actions)."""
    original = health_interpretation.scientific_range

    async def limited(*args, **kwargs):
        result = await original(*args, **kwargs)
        for day in result["days"]:
            if day.get("result") is not None:
                skip = ("garmin.sleep_seconds", "input_budget_exceeded")
                day["result"]["scope"]["skipped"].append(skip)
        return result

    ordered = settings.model_copy(update={"source_precedence_health": "GARMIN,FITBIT"})
    request = {"action": "sleep", "basis": "selected", **window(DAY - timedelta(days=2), DAY)}
    with patch.object(health_interpretation, "scientific_range", limited):
        return await read_health(sessions, request, settings=ordered)


def leaves(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, f"{path}[{index}]")
    else:
        yield path, value


def flat(replies: dict[str, dict]) -> dict[str, object]:
    return {
        f"{name}{path}": value for name, reply in replies.items() for path, value in leaves(reply)
    }


@dataclass
class Scan:
    fields: int = 0
    keyed: int = 0
    plain_dependent: list = None  # type: ignore[assignment]


def compare(archive: tuple[dict, dict], keys: tuple[str, str], noise=frozenset()) -> Scan:
    """``archive[i][mode]`` -> flattened replies. Flags key-independent, archive-dependent.
    ``noise``: paths that already differ between two archives with the SAME hidden values (a
    database server clock, for example); they depend on the run, not on a hidden value."""
    first, second = archive
    scan = Scan(plain_dependent=[])
    paths = set(first[keys[0]]) | set(second[keys[0]])
    for path in sorted(paths):
        scan.fields += 1
        if path in noise:
            continue
        a1, a2 = first[keys[0]].get(path, "<absent>"), first[keys[1]].get(path, "<absent>")
        b1, b2 = second[keys[0]].get(path, "<absent>"), second[keys[1]].get(path, "<absent>")
        if a1 != a2:
            scan.keyed += 1
            # A keyed field must keep its length and shape under every key.
            assert type(a1) is type(a2) and len(str(a1)) == len(str(a2)), (path, a1, a2)
            if isinstance(a1, str) and plain_segment_differs(a1, a2, b1, b2):
                scan.plain_dependent.append((path + " (unkeyed segment)", a1, b1))
            continue
        if a1 != b1 or b1 != b2:
            scan.plain_dependent.append((path, a1, b1))
    return scan


_SEGMENTS = re.compile(r"([.:/ ])")


def plain_segment_differs(a1: str, a2: str, b1: object, b2: object) -> bool:
    """In a string keyed in some part, a part equal under both keys must not differ between the
    archives (that part would be a key-free function of the hidden value)."""
    if not isinstance(b1, str) or not isinstance(b2, str):
        return True
    parts = [_SEGMENTS.split(value) for value in (a1, a2, b1, b2)]
    if len({len(part) for part in parts}) != 1:
        return True
    return any(x1 == x2 and y1 == y2 and x1 != y1 for x1, x2, y1, y2 in zip(*parts, strict=True))


def check_scan(scan: Scan, keys: tuple[str, str]) -> None:
    print(
        f"SCAN {keys}: {scan.fields} fields, {scan.keyed} keyed, "
        f"{len(scan.plain_dependent)} unkeyed and hidden-dependent"
    )
    groups = Counter(re.sub(r"\[\d+\]", "[]", path) for path, _, _ in scan.plain_dependent)
    for shape, number in sorted(groups.items()):
        print(f"  UNKEYED-SHAPE {number:4d} {shape}")
    for path, left, right in scan.plain_dependent[:40]:
        print("  UNKEYED", path, str(left)[:70], "|", str(right)[:70])
    assert scan.plain_dependent == []


def check_coverage(replies: dict[str, dict]) -> None:
    """Round 3: the scan reaches every summary kind it can seed, and session overlaps that name a
    neighbour the filter or the page left out (review B2)."""
    kinds = {row.get("kind") for reply in replies.values() for row in reply.get("summaries", [])}
    print(f"SCAN summary kinds: {sorted(kinds)}")
    assert SUMMARY_KINDS <= kinds, SUMMARY_KINDS - kinds
    filtered = replies["sessions-filtered"]["summaries"]
    shown = {row["evidence"][0]["record"] for row in filtered}
    assert any(set(row["overlaps"]) - shown for row in filtered)
    assert replies["sessions-page"]["summaries"][0]["overlaps"]


async def internal_plain(sessions) -> tuple[set[str], set[str]]:
    """What the server holds unkeyed: stored digests, members, cache digests and session ids."""
    found: set[str] = set()
    choices: set[str] = set()
    async with sessions() as session:
        for model, provider in ((GarminRawRecord, "garmin"), (AppleRawRecord, "apple")):
            for identifier, sha in (
                await session.execute(select(model.id, model.body_sha256))
            ).all():
                found |= {sha, f"raw.{provider}.{identifier}.{sha}"}
        for identifier, digest in (
            await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))
        ).all():
            if identifier is not None and digest:
                found.add(digest)
        results = (await session.scalars(select(DerivedDay.result))).all()
    for result in results:
        for path, value in leaves(result):
            if isinstance(value, str) and (
                path.endswith((".digest", "session_id", "evidence_digest"))
                and (HEX64.fullmatch(value) or value.startswith("s."))
            ):
                found.add(value)
            if isinstance(value, str) and (
                path == ".sleep.main_session_key" or _CACHE_CHOICE.fullmatch(path)
            ):
                assert _CHOICE.fullmatch(value)
                choices.add(value)
    assert choices
    return found, choices


_CHOICE = re.compile(r"sleep\.[0-9a-f]{32}")
_CACHE_CHOICE = re.compile(r"\.sleep\.sessions\[\d+\]\.key")
_CHOICE_PATH = re.compile(
    r".*(\.derived\.days\[\d+\]\.result\.sleep\."
    r"(main_session_key|sessions\[\d+\]\.key)|"
    r"\.summaries\[\d+\]\.(main_session_key|sessions\[\d+\]\.session_key))"
)


def check_sleep_choices(modes, local):
    paths = {}
    for mode, fields in modes.items():
        paths[mode] = {}
        for path, value in fields.items():
            if isinstance(value, str):
                assert not any(key in value for key in local), (mode, path)
                if _CHOICE_PATH.fullmatch(path):
                    assert _CHOICE.fullmatch(value), (mode, path)
                    paths[mode][path] = value
        assert {re.sub(r"\[\d+\]", "[]", path[path.index(".") :]) for path in paths[mode]} >= {
            ".derived.days[].result.sleep.main_session_key",
            ".derived.days[].result.sleep.sessions[].key",
            ".summaries[].main_session_key",
            ".summaries[].sessions[].session_key",
        }
    first = paths[MODES[0]]
    assert all(values.keys() == first.keys() for values in paths.values())
    for path in first:
        assert len({values[path] for values in paths.values()}) == len(MODES), path


async def test_recipient_scan_finds_no_unkeyed_function_of_hidden_values(
    sessions, monkeypatch, time_machine
):
    time_machine.move_to(fit_factory.START + timedelta(days=1), tick=False)
    flattened: list[dict[str, dict]] = []
    async with second_archive(sessions) as other, second_archive(sessions) as twin:
        # The twin holds the first archive's hidden values: what differs between those two is
        # run noise, never a function of a hidden value.
        await seed(twin, HIDDEN[0], monkeypatch)
        twin_replies = flat(await read_all(twin, "token-1"))
        report = []
        for factory, hidden in ((sessions, HIDDEN[0]), (other, HIDDEN[1])):
            await seed(factory, hidden, monkeypatch)
            modes = {}
            for mode in MODES:
                modes[mode] = flat(await read_all(factory, mode))
            flattened.append(modes)
            internal, choices = await internal_plain(factory)
            check_sleep_choices(modes, choices)
            if factory is sessions:
                plain = internal
                replies = await read_all(factory, "token-1")
                for name, reply in replies.items():
                    state = reply.get("code") or reply.get("derived", {}).get("detail") or "ok"
                    print(f"SCAN read {name}: {state}, {sum(1 for _ in leaves(reply))} fields")
                check_coverage(replies)
        first_run = flattened[0]["token-1"]
        noise = frozenset(
            path
            for path in set(first_run) | set(twin_replies)
            if first_run.get(path, "<absent>") != twin_replies.get(path, "<absent>")
        )
        print(
            f"SCAN run noise (differs between two archives with equal hidden values): "
            f"{sorted(noise)}"
        )
        # Noise may only be clock fields or sealed archive cursors (a fresh random nonce per
        # read); anything else would hide a real difference.
        allowed = {"first_seen", "last_seen", "last_record_at", "next_cursor", "chunk_cursor"}
        assert all(path.rsplit(".", 1)[-1] in allowed for path in noise), noise
        assert all(
            path.startswith(("archive-", "devices.")) or not path.endswith("cursor")
            for path in noise
        ), noise
        for keys in (("token-1", "token-2"), ("development-1", "development-2")):
            scan = compare((flattened[0], flattened[1]), keys, noise)
            report.append((keys, scan.fields, scan.keyed, len(scan.plain_dependent)))
            check_scan(scan, keys)
        # No selection reply carries a plain value the server holds. An archive page may, only as
        # the P10 witness of a record it delivers whole (its body is in the same reply).
        delivered_plain = []
        for path, value in flattened[0]["token-1"].items():
            if isinstance(value, str) and value in plain:
                delivered_plain.append(path)
                print("  PLAIN", path, value[:40])
        whole = {
            f"archive-{name}.records[{index}].evidence_id"
            for name in ("garmin", "apple", "google", "demo", "manual", "fit")
            for index, record in enumerate(replies[f"archive-{name}"].get("records", []))
            if record.get("representation") == "raw" and "payload_policy" not in record
        }
        print(
            f"SCAN plain internal values {len(plain)}; delivered equal {len(delivered_plain)}, "
            f"all of them witnesses of whole-delivered archive records: "
            f"{set(delivered_plain) <= whole}"
        )
        assert set(delivered_plain) <= whole
        # No delivered value is, or contains, a hidden value.
        for hidden in HIDDEN:
            for mode in flattened:
                for path, value in (
                    item for replies_ in mode.values() for item in replies_.items()
                ):
                    text = str(value)
                    assert str(hidden.account) not in text, path
                    assert hidden.path not in text and hidden.path.rsplit("/", 1)[1] not in text, (
                        path
                    )
        # The +-100,000 search against every 64-hex value and member string in the replies.
        bodies = await archive_bodies(
            sessions,
            keyed_settings(b"synthetic scan token-1"),
            "garmin",
            str(DAY),
            str(DAY),
            "heart-rate",
        )
        (identifier,) = bodies
        guess = garmin_guess(bodies)
        delivered = set()
        for value in flat(replies).values():
            if isinstance(value, str) and (
                HEX64.fullmatch(value) or DIRECT.fullmatch(value) or value.startswith("s.")
            ):
                delivered |= {value, value[-64:]}

        def hit(candidate, targets):
            guess.apply(candidate)
            member = guess.members[identifier]
            return (
                member in targets
                or member[-64:] in targets
                or evidence_for([member]).digest in targets
            )

        found = search(around(HIDDEN[0].account, 100_000), lambda c: hit(c, delivered))
        print(
            f"SCAN recovery over {len(delivered)} delivered values: tried {found.tried}, "
            f"found {found.found}, {found.seconds:.1f} s"
        )
        assert found.found is None and found.tried == 200_001
        control = search(around(HIDDEN[0].account, 100_000), lambda c: hit(c, plain))
        print(
            f"SCAN positive control on internal plain values: found {control.found} "
            f"after {control.tried}"
        )
        assert control.found == HIDDEN[0].account


def test_segment_check_catches_a_partly_keyed_string():
    keyed = "raw.garmin.17.{}"
    assert not plain_segment_differs(*(keyed.format(tag) for tag in ("a1", "a2", "b1", "b2")))
    # The tag changes with the key, but the middle part is plain and follows the archive.
    partly = ("x.111.a1", "x.111.a2", "x.222.b1", "x.222.b2")
    assert plain_segment_differs(*partly)
    assert plain_segment_differs("x.a1", "x.a2", "x.y.b1", "x.y.b2")  # a different shape


async def test_plugin_relay_frames_carry_no_hidden_dependent_value(sessions, tmp_path):
    """Round 3, B1 in recipient terms: two archives differ only in the Garmin account member. A
    read plugin that echoes what its call read (all three reads) reaches the bridge as the same
    fixed refusal from both archives; one that returns values only reaches it unchanged and
    equal. The plain members the plugin received do differ (positive control)."""
    from test_umay_plugin_result_evidence import host_for, read, relayed
    from test_umay_selection_witness import seed_garmin

    from app.core.plugin_evidence_codec import wire_data

    def plugin(method, echo, seen):
        async def tool(call, arguments):
            page, evidence = await read(call, method)
            seen["member"] = evidence.ids[0]
            if echo:
                return wire_data(page)
            rows = getattr(page, "rows", ())
            return {"values": [row.value for row in rows], "count": evidence.count}

        return tool

    frames = {}
    async with second_archive(sessions) as other:
        for label, factory, hidden in (("a", sessions, HIDDEN[0]), ("b", other, HIDDEN[1])):
            await seed_garmin(factory, 2, pk=hidden.account)
            host = host_for(factory, tmp_path / label)
            for method in ("daily", "sleep", "coverage"):
                for echo in (True, False):
                    seen = {}
                    result, _ = await relayed(host, plugin(method, echo, seen))
                    frames[label, method, echo] = result, seen["member"]
    for method in ("daily", "sleep", "coverage"):
        for echo in (True, False):
            (left, member_a), (right, member_b) = (
                frames["a", method, echo],
                frames["b", method, echo],
            )
            assert member_a != member_b
            assert left == right and left["success"] is (not echo)
            text = left["contentItems"][0]["text"]
            for member in (member_a, member_b):
                assert member[-64:] not in text and member[-64:][:8] not in text
