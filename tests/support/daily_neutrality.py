"""Storage, proof and ordinary-response observations of fixed synthetic archives.

The same observation runs on the fixed parent assembly and on the current tree: the
literal parent results live in ``tests/support/daily_neutrality_parent.py`` with their
provenance. Nothing here reads git, an external report or a machine path at runtime.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import count
from unittest.mock import patch
from uuid import UUID

import time_machine
from derived_records import DAY, PHONE, T0, sleep, steps, store, summary
from sqlalchemy import Text, cast, select, text

from app.core.config import Settings
from app.db.base import Base
from app.models.derived import DerivedDay

FROZEN = datetime(2026, 12, 1, tzinfo=UTC)
REST = "daily-resting-heart-rate"
OXYGEN = "daily-oxygen-saturation"


def digest(value: bytes | str) -> str:
    return sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


@asynccontextmanager
async def fixed_identities() -> AsyncIterator[None]:
    """Every UUID primary key draws from its own counter: raw rows from UUID(int=1) on (the
    earlier proof probe's spelling), each other table in its own high range."""
    with ExitStack() as stack:
        # 0064's table is numbered last: the parent's literals keep the ranges they were read with.
        tables = sorted(
            Base.metadata.tables.values(),
            key=lambda table: (table.name == "archive_redactions", str(table)),
        )
        for position, table in enumerate(tables):
            column = table.c.get("id")
            if column is None or column.default is None or not callable(column.default.arg):
                continue
            base = 0 if table.name == "raw_health_data" else (position + 1) << 64
            numbers = count(1)
            stack.enter_context(patch.dict(column.__dict__))
            stack.enter_context(
                patch.object(
                    column.default,
                    "arg",
                    lambda _context, base=base, numbers=numbers: UUID(int=base + next(numbers)),
                )
            )
            column.__dict__.pop("_default_description_tuple", None)
        yield


def google_settings(sources: str = "google") -> Settings:
    """Fixed synthetic key material and namespace: keyed digests are then reproducible
    across processes and engines (the archive is always passed explicitly)."""
    return Settings(
        _env_file=None,
        app_env="test",
        healthos_sources=sources,
        app_ui_token="synthetic-neutrality-key-" + "0" * 24,
        database_url="sqlite+aiosqlite:///synthetic-neutrality",
    )


# Each case seeds one archive and yields once per version to observe; the window is the
# dates its reads ask for.
type Seed = Callable[[object], AsyncIterator[str]]


async def _ordinary(sessions):
    await store(sessions, "steps", steps("walk", 4321, T0 + timedelta(hours=7)))
    await store(sessions, REST, summary(REST, "valid", beatsPerMinute=57))
    yield "only"


async def _mixed(sessions):
    await store(sessions, "steps", steps("walk", 0, T0 + timedelta(hours=7)))
    await store(sessions, REST, summary(REST, "valid", beatsPerMinute=57))
    await store(sessions, REST, summary(REST, "negative", beatsPerMinute=-1))
    await store(sessions, "sleep", sleep("zero", summary={"minutesAsleep": 0}))
    yield "only"


async def _neighbor(sessions):
    """A negative neighbor beside a valid value, on a summary and on an interval."""
    await store(
        sessions,
        OXYGEN,
        summary(OXYGEN, "valid", averagePercentage=97),
        summary(OXYGEN, "negative", source=PHONE, averagePercentage=-1),
    )
    await store(
        sessions,
        "steps",
        steps("valid", 20, T0 + timedelta(hours=2)),
        steps("negative", -5, T0 + timedelta(hours=4)),
    )
    yield "only"


async def _mixed_sleep(sessions):
    """A valid sleep day with a staged night and a summary-only nap."""
    night = T0 - timedelta(hours=1)
    await store(
        sessions,
        "sleep",
        sleep(
            "night",
            night,
            night + timedelta(hours=7),
            stages=[
                {
                    "type": "light",
                    "startTime": night.isoformat(),
                    "endTime": (night + timedelta(hours=3)).isoformat(),
                },
                {
                    "type": "deep",
                    "startTime": (night + timedelta(hours=3)).isoformat(),
                    "endTime": (night + timedelta(hours=7)).isoformat(),
                },
            ],
        ),
        sleep(
            "nap",
            T0 + timedelta(hours=14),
            T0 + timedelta(hours=15),
            summary={"minutesAsleep": 45},
        ),
    )
    yield "only"


async def _multiday(sessions):
    """Step intervals across midnight on both sides of the requested day."""
    await store(
        sessions,
        "steps",
        steps("before", 600, T0 - timedelta(hours=1), T0 + timedelta(hours=1)),
        steps("noon", 1200, T0 + timedelta(hours=12)),
        steps("after", 300, T0 + timedelta(hours=23), T0 + timedelta(hours=26)),
    )
    yield "only"


async def _sixty_five(sessions):
    """65 adjacent one-minute 1s and a raw-only neighbor without a normalized row."""
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(65)),
    )
    await store(sessions, "steps", steps("raw-only", 1e100, T0 + timedelta(hours=5)))
    yield "only"


async def _providers(sessions):
    """The five-day three-provider fixture (Google, Garmin, Apple resting heart rate)."""
    dates = [DAY + timedelta(days=offset) for offset in range(-1, 4)]
    await _store_providers(sessions, dates)
    yield "only"


async def _store_providers(sessions, dates):
    from apple_norm_records import quantity
    from test_apple_readers import ingest
    from test_daily_validity_consumers import add_garmin_rest

    await store(
        sessions,
        REST,
        *(
            summary(REST, day.isoformat(), day=day, beatsPerMinute=61 if day == DAY else 0)
            for day in dates
        ),
    )
    await add_garmin_rest(sessions, dates[1], 56, primary=True)
    await add_garmin_rest(sessions, dates[2], 57)
    await ingest(
        sessions,
        *(
            quantity("RestingHeartRate", 58, "count/min", T0 + (day - DAY) + timedelta(hours=8))
            for day in dates[1:4]
        ),
    )


async def _correction(sessions):
    """A real session correction: the awake stage changes 3601 s -> 0 s; each version is
    observed separately."""
    from test_daily_validity_consumers import write_awake_correction

    await store(
        sessions,
        "sleep",
        *(sleep(f"admitted-{i:02}", T0, T0 + timedelta(hours=4)) for i in range(65)),
        sleep("correction", T0, T0 + timedelta(hours=1)),
    )
    await write_awake_correction(sessions, "3601s")
    yield "awake-3601"
    await write_awake_correction(sessions, "0s")
    yield "awake-0"


# name -> (seed, first, last, sources)
CASES: dict[str, tuple[Seed, date, date, str]] = {
    "ordinary": (_ordinary, DAY, DAY, "google"),
    "mixed": (_mixed, DAY, DAY, "google"),
    "neighbor": (_neighbor, DAY, DAY, "google"),
    "mixed-sleep": (_mixed_sleep, DAY, DAY, "google"),
    "multi-day-steps": (_multiday, DAY - timedelta(days=1), DAY + timedelta(days=1), "google"),
    "sixty-five": (_sixty_five, DAY, DAY, "google"),
    "three-providers": (_providers, DAY - timedelta(days=1), DAY + timedelta(days=3), "apple"),
    "correction": (_correction, DAY, DAY, "google"),
}


async def _alembic_head(sessions) -> None:
    """The package export records the schema head; a SQLite archive has no migration row."""
    from support.migration_chain import HEAD

    async with sessions.begin() as session:
        if session.bind.dialect.name != "sqlite":
            return
        found = await session.scalar(
            text("SELECT count(*) FROM sqlite_master WHERE name = 'alembic_version'")
        )
        if not found:
            await session.execute(text("CREATE TABLE alembic_version (version_num varchar(64))"))
            await session.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:head)"), {"head": HEAD}
            )


async def storage(sessions, settings: Settings) -> dict:
    """The derived cache rows as stored (raw text, compact canonical UTF-8), their
    revisions and build counts, the ledger's derived_days proofs, the package day proofs
    and the package's ordered daily check bytes with and without derived rows."""
    from test_package_options import archive_at
    from test_package_rebuild import _ledger

    from app.cli.package_checks import daily_checks
    from app.services.archive.package import export
    from app.services.dashboard_views import package_checks

    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    DerivedDay.day,
                    DerivedDay.timezone,
                    DerivedDay.method,
                    DerivedDay.revision,
                    DerivedDay.built_revision,
                    DerivedDay.build_count,
                    cast(DerivedDay.result, Text),
                    DerivedDay.result,
                ).order_by(DerivedDay.day, DerivedDay.timezone, DerivedDay.method)
            )
        ).all()
        context = package_checks.PackageDayContext.from_settings(settings, FROZEN)
        proofs = [row async for row in package_checks.iter_package_days(session, context)]
    cache = [
        [
            str(day),
            zone,
            method,
            revision,
            built,
            builds,
            len(stored.encode()) if stored is not None else None,
            digest(stored) if stored is not None else None,
            digest(canonical(result)),
        ]
        for day, zone, method, revision, built, builds, stored, result in rows
    ]
    with patch.object(export, "get_settings", lambda: settings):
        ledger = await _ledger(sessions)
        packages = {}
        for include in (True, False):
            with await archive_at(
                sessions, export.ExportOptions(derived=include), daily_checks(settings)
            ) as archive:
                packages[str(include)] = [
                    [name, digest(archive.read(name))]
                    for name in archive.namelist()
                    if name.startswith("checks/daily")
                ]
    return {
        "cache": cache,
        "derived_days": list(ledger.digests["derived_days"]),
        "proofs": digest(canonical(proofs)),
        "proof_rows": len(proofs),
        "package_checks": packages,
    }


def _queries(first: date, last: date) -> list[tuple[str, dict]]:
    window = {"start_date": str(first), "end_date": str(last), "timezone": "UTC"}
    reads = [
        ("baseline", {"action": "baseline"}),
        ("baseline-streams", {"action": "baseline", "basis": "streams"}),
        ("baseline-selected", {"action": "baseline", "basis": "selected"}),
        ("baseline-selected-steps", {"action": "baseline", "basis": "selected", "metric": "steps"}),
        ("analyze", {"action": "analyze"}),
        (
            "relationship",
            {"action": "relationship", "metric": "steps", "other_metric": "resting_bpm"},
        ),
        ("sleep", {"action": "sleep"}),
        ("sleep-selected", {"action": "sleep", "basis": "selected"}),
        ("daily", {"action": "daily"}),
    ]
    return [(name, window | arguments) for name, arguments in reads]


def _without_summary_counts(reply: dict) -> dict:
    """A compact daily reply in its summary detail, without each stream's
    ``observation_count``: S1.15 replaces the parent's observation-list length there by the
    sealed member count (tests/test_daily_admission_members.py owns that change). The full
    detail and every other field stay compared byte for byte."""
    derived = reply.get("derived")
    if not isinstance(derived, dict) or derived.get("detail") != "summary":
        return reply
    days = [
        item
        if not item.get("result")
        else item
        | {
            "result": item["result"]
            | {
                "streams": [
                    {key: value for key, value in group.items() if key != "observation_count"}
                    for group in item["result"]["streams"]
                ]
            }
        }
        for item in derived["days"]
    ]
    return reply | {"derived": derived | {"days": days}}


async def _paged(sessions, settings, arguments: dict) -> list[dict]:
    from app.services.umay.codex_health import read_health

    pages, cursor = [], None
    for _ in range(50):
        page = await read_health(
            sessions,
            arguments | {"limit": 1} | ({"cursor": cursor} if cursor else {}),
            settings=settings,
        )
        pages.append(page)
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return pages


async def _dashboard(sessions, settings, last: date) -> dict:
    from test_dashboard_explanation import OPT_IN, board_client

    from app.api import dashboard

    def configure(app):
        app.state.settings = settings
        app.dependency_overrides[dashboard.baseline_sessions] = lambda: sessions

    found = {}
    params = {"end_date": str(last), "timezone": "UTC"}
    async with board_client(sessions, configure=configure) as client:
        board = await client.get("/api/dashboard", params=params | {"days": 1}, headers=OPT_IN)
        found["board"] = [board.status_code, digest(board.content)]
        plain = await client.get("/api/dashboard/baseline", params=params)
        found["baseline"] = [plain.status_code, digest(plain.content)]
        view = board.json()
        [row] = [item for item in view["days"] if item["date"] == str(last)]
        sources = {
            metric: cell["selected"]
            for metric, cell in row["sources"].items()
            if isinstance(cell, dict) and cell.get("selected") is not None
        }
        if sources:
            shown = await client.get(
                "/api/dashboard/baseline",
                params=params
                | {
                    "selection_key": view["selection_key"],
                    "displayed_sources": json.dumps(sources, separators=(",", ":")),
                },
            )
            found["baseline-displayed"] = [
                shown.status_code,
                digest(shown.content),
                shown.headers.get("x-healthos-baseline-rows"),
            ]
    return found


# The parent's summary-detail stream counts (its observation-list length) of the only
# summary-detail replies of the matrix: correction D has exactly one Google sleep stream,
# 66 in the parent for both versions (the closing round's design). Filled from the parent's
# statement, never from the current tree.
_CORRECTION_SLEEP = [
    "2026-09-29",
    "sleep_seconds",
    "GOOGLE",
    "kaynak-edbcc8893a5aca463163468f5121a3e6b228c474359185871f0e8c1686049744",
    "session_asleep_estimate",
    0,
]
PARENT_SUMMARY_COUNTS: dict[tuple[str, str], list] = {
    ("correction", "awake-3601"): [[*_CORRECTION_SLEEP, 66]],
    ("correction", "awake-0"): [[*_CORRECTION_SLEEP, 66]],
}
# The current vector, before any normalization (S1.15's sealed member count): the 3601 s
# version's corrected session is no member (65), the 0 s version's is (66). Every other
# position of the matrix's replies equals the parent's (compared in full).
SUMMARY_COUNTS: dict[tuple[str, str], list] = {
    ("correction", "awake-3601"): [[*_CORRECTION_SLEEP, 65]],
    ("correction", "awake-0"): [[*_CORRECTION_SLEEP, 66]],
}


def summary_counts(reply: dict) -> list:
    """A summary-detail compact daily reply's stream counts, before any normalization: by
    date, stream identity (metric, provider, source, definition) and position."""
    derived = reply.get("derived")
    if not isinstance(derived, dict) or derived.get("detail") != "summary":
        return []
    return [
        [
            item["date"],
            group.get("metric"),
            group.get("provider"),
            group.get("source"),
            group.get("definition"),
            position,
            group.get("observation_count"),
        ]
        for item in derived["days"]
        if item.get("result")
        for position, group in enumerate(item["result"]["streams"])
    ]


def _restored(reply: dict, parent: list) -> dict:
    """A copy of a summary-detail reply with each stream count set to the parent's own
    at the same date, identity and position (the vector must agree on everything else)."""
    restored = json.loads(json.dumps(reply))
    current = summary_counts(restored)
    if [row[:6] for row in current] != [row[:6] for row in parent]:
        raise AssertionError(("summary stream identities differ", current, parent))
    rows = {tuple(row[:6]): row[6] for row in parent}
    for item in restored["derived"]["days"]:
        for position, group in enumerate((item.get("result") or {}).get("streams", [])):
            key = (
                item["date"],
                group.get("metric"),
                group.get("provider"),
                group.get("source"),
                group.get("definition"),
                position,
            )
            group["observation_count"] = rows[key]
    return restored


async def reads(
    sessions, settings: Settings, first: date, last: date, *, parent_counts: list | None = None
) -> dict:
    """The ordinary responses of every daily-derived consumer over the window. A
    summary-detail compact daily reply also records its complete count vector and the
    full digest of a copy with only the parent's counts restored (``parent_counts``)."""
    from app.services.umay.codex_health import read_health

    found = {}
    for name, arguments in _queries(first, last):
        reply = await read_health(sessions, arguments, settings=settings)
        found[name] = digest(canonical(_without_summary_counts(reply)))
        if name == "daily" and parent_counts is not None:
            found["daily-counts"] = canonical(summary_counts(reply))
            found["daily-full"] = digest(canonical(_restored(reply, parent_counts)))
    pages = await _paged(sessions, settings, _queries(first, last)[1][1])
    found["baseline-streams-paged"] = [digest(canonical(page)) for page in pages]
    found["dashboard"] = await _dashboard(sessions, settings, last)
    return found


async def builds(sessions, settings: Settings, first: date, last: date) -> list[int]:
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation.derived import build_range

    context = selected_build_context(settings)
    return [
        await build_range(sessions, first, last, "UTC", context=selected)
        for selected in (None, context)
    ]


async def observe_version(
    sessions, settings: Settings, first: date, last: date, *, parent_counts: list | None = None
) -> dict:
    """Cold builds of both methods, storage, every read, storage again, a warm rebuild
    (no build) and the reads repeated."""
    cold = await builds(sessions, settings, first, last)
    before = await storage(sessions, settings)
    answered = await reads(sessions, settings, first, last, parent_counts=parent_counts)
    after = await storage(sessions, settings)
    warm = await builds(sessions, settings, first, last)
    again = await reads(sessions, settings, first, last, parent_counts=parent_counts)
    return {
        "cold_builds": cold,
        "storage": before,
        "reads": answered,
        "storage_after_reads": after,
        "warm_builds": warm,
        "reads_repeated_equal": again == answered,
        "storage_after_repeat_equal": await storage(sessions, settings) == after,
    }


def flatten(name: str, version: str, observed: dict) -> dict[str, str]:
    """One literal per observed fact: ``case/version/fact -> text``."""
    prefix = f"{name}/{version}"
    stored = observed["storage"]
    flat = {
        f"{prefix}/builds": " ".join(map(str, observed["cold_builds"] + observed["warm_builds"])),
        f"{prefix}/derived_days": " ".join(map(str, stored["derived_days"])),
        f"{prefix}/proofs": f"{stored['proof_rows']} {stored['proofs']}",
        f"{prefix}/storage_after_reads": digest(canonical(observed["storage_after_reads"])),
        f"{prefix}/repeated": f"{observed['reads_repeated_equal']} "
        f"{observed['storage_after_repeat_equal']}",
    }
    for day, zone, method, *counts, length, text_digest, canonical_digest in stored["cache"]:
        key = f"{prefix}/cache/{day} {zone} {method}"
        flat[key] = " ".join(map(str, (*counts, length, text_digest)))
        flat[key + " canonical"] = canonical_digest
    for derived, files in stored["package_checks"].items():
        for file, value in files:
            flat[f"{prefix}/package/{derived}/{file}"] = value
    for read, value in observed["reads"].items():
        if isinstance(value, dict):
            for part, (status, body, *rows) in value.items():
                flat[f"{prefix}/{read}/{part}"] = f"{status} {body}"
                if rows:
                    flat[f"{prefix}/{read}/{part}/rows"] = str(rows[0])
        elif isinstance(value, list):
            for page, found in enumerate(value):
                flat[f"{prefix}/{read}/{page}"] = found
        else:
            flat[f"{prefix}/{read}"] = value
    return flat


async def observe_case(sessions, name: str) -> dict[str, dict]:
    seed, first, last, sources = CASES[name]
    settings = google_settings(sources)
    await _alembic_head(sessions)
    observed = {}
    with time_machine.travel(FROZEN, tick=False):
        async with fixed_identities():
            async for version in seed(sessions):
                parent = PARENT_SUMMARY_COUNTS.get((name, version))
                observed[version] = await observe_version(
                    sessions, settings, first, last, parent_counts=parent
                )
    return observed
