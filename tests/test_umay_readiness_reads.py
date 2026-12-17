"""Readiness (round 6): one claim about forms, pinned against the real reads (invented values).

``healthos umay-readiness`` counts the live record ids whose form the selection cannot send and
exits 1 if there is one. It no longer predicts which reads include a record. Each case pins the
CLI exit code together with the actual Umay reads:

* the reviewer's five round-5 rows and the round-5 review's rows are live ids of a refused form:
  exit 1 and counted, whether or not a read includes them (a read that would is refused; the
  reads tried here show which);
* the soundness property, tested one way only: if any read refuses for an id's form, readiness
  exited 1."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from cli_records import cli_database as cli_database
from derived_records import point, read, store, streams
from support.daily_admission import assert_umay_civil_replies
from test_cli_archive_commands import RUNNER, cli

from app.services.umay.codex_health import read_health
from app.services.umay.selection_readiness import RECORD_DATA_TYPES

H = "b" * 64
DAY = date(2026, 9, 29)
MIDNIGHT = datetime(2026, 9, 29, tzinfo=UTC)


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def reads_over(sessions, requests: list[dict], days: list[date]) -> list[dict]:
    async def run():
        return [
            await read_health(
                sessions,
                {**request, "start_date": str(day), "end_date": str(day), "timezone": "UTC"},
            )
            for request in requests
            for day in days
        ]

    return asyncio.run(run())


def seed(sessions, kind: str, payload: dict, name: str = H) -> None:
    asyncio.run(store(sessions, kind, point(kind, "x", payload) | {"name": name}))


RESTING = [{"action": "daily"}, {"action": "baseline", "metric": "resting_bpm"}]
STEPS = [
    {"action": "daily"},
    {"action": "baseline", "metric": "steps"},
    {"action": "intraday", "data_type": "steps"},
]
ROWS = {
    "resting heart rate, only an interval end at midnight": (
        "daily-resting-heart-rate",
        {"date": str(DAY), "beatsPerMinute": 55, "interval": {"endTime": iso(MIDNIGHT)}},
        RESTING,
        [DAY - timedelta(days=1), DAY],
    ),
    "resting heart rate, both bounds on another day": (
        "daily-resting-heart-rate",
        {
            "date": str(DAY),
            "beatsPerMinute": 55,
            "interval": {
                "startTime": iso(MIDNIGHT + timedelta(days=7)),
                "endTime": iso(MIDNIGHT + timedelta(days=7)),
            },
        },
        RESTING,
        [DAY, DAY + timedelta(days=7)],
    ),
    "steps with reversed bounds": (
        "steps",
        {
            "count": 120,
            "interval": {
                "startTime": iso(MIDNIGHT + timedelta(days=7)),
                "endTime": iso(MIDNIGHT),
            },
        },
        STEPS,
        [DAY, DAY + timedelta(days=7)],
    ),
    "heart rate ending 800 days before it starts": (
        "heart-rate",
        {
            "beatsPerMinute": 60,
            "interval": {
                "startTime": iso(MIDNIGHT),
                "endTime": iso(MIDNIGHT - timedelta(days=800)),
            },
        },
        [{"action": "intraday", "data_type": "heart-rate"}],
        [DAY, DAY - timedelta(days=800)],
    ),
    "vo2 max ending 800 days before it starts": (
        "daily-vo2-max",
        {
            "date": str(DAY),
            "vo2Max": 40,
            "interval": {
                "startTime": iso(MIDNIGHT),
                "endTime": iso(MIDNIGHT - timedelta(days=800)),
            },
        },
        [{"action": "physiology", "data_type": "daily-vo2-max"}],
        [DAY, DAY - timedelta(days=800)],
    ),
}


RESTING_LABELS = tuple(label for label in ROWS if label.startswith("resting heart rate,"))


@pytest.mark.parametrize("label", ROWS, ids=ROWS.keys())
def test_a_record_no_read_includes_is_still_counted(cli_database, label, caplog):
    """Readiness counts the live form. Each requested day pins whether Umay reaches it."""
    kind, payload, requests, days = ROWS[label]
    seed(cli_database, kind, payload)
    replies = reads_over(cli_database, requests, days)
    refused_days = {DAY} if label in RESTING_LABELS else set()
    assert_umay_civil_replies(replies, requests, days, refused_days, H, caplog.records)
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert f"cannot be sent / gönderilemez: {kind}: bare_digest: 1" in result.stdout
    assert H[:8] not in result.output


@pytest.mark.parametrize("label", RESTING_LABELS)
def test_supported_civil_resting_name_can_be_sent(cli_database, label):
    kind, payload, requests, days = ROWS[label]
    name = "users/me/dataPoints/synthetic-civil-rest"
    seed(cli_database, kind, payload, name)
    replies = reads_over(cli_database, requests, days)
    assert len(replies) == 4
    for (_, day), reply in zip(
        [(request, day) for request in requests for day in days], replies, strict=True
    ):
        assert "code" not in reply and "error" not in reply
        assert (name in str(reply)) == (day == DAY)
    [local] = streams(asyncio.run(read(cli_database)), "resting_bpm")
    assert local["value"] == 55
    assert RUNNER.invoke(cli.app, ["umay-readiness"]).exit_code == 0


def test_a_zero_length_step_refuses_daily_and_the_check(cli_database):
    one = MIDNIGHT + timedelta(hours=1)
    seed(
        cli_database,
        "steps",
        {"count": 5, "interval": {"startTime": iso(one), "endTime": iso(one)}},
    )
    [daily] = reads_over(cli_database, [{"action": "daily"}], [DAY])
    assert daily["code"] == "evidence_form_unsupported"
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert "cannot be sent / gönderilemez: steps: bare_digest: 1" in result.stdout


def test_a_short_device_token_is_a_google_name(cli_database):
    """Only ``kaynak-`` is ever shortened to 8 hex; ``cihaz-`` is 64."""
    name = "cihaz-deadbeef"
    seed(cli_database, "daily-resting-heart-rate", {"date": str(DAY), "beatsPerMinute": 55}, name)
    for reply in reads_over(cli_database, RESTING, [DAY]):
        assert "code" not in reply and name in str(reply)
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 0, result.output


# Generated rows: for every record-producing type, invented rows with a refusable name and random
# bounds (absent, reversed, zero-length, long, far apart) and with or without a date and a
# measurement. One direction only: if any read tried here refuses for the id's form, readiness
# exited 1. The reads tried include one-day windows on each stored day in three zones and
# seven-day windows around them (the round-5 review's loader-padding case).
def _measurement(kind: str) -> str:
    from app.services.interpretation.canonical_daily import DAILY_FIELDS
    from app.services.interpretation.interpretation_measures import PHYSIOLOGY, QUANTITIES

    if kind in DAILY_FIELDS:
        return next(iter(DAILY_FIELDS[kind][2]))
    catalog = PHYSIOLOGY | QUANTITIES
    if kind in catalog:
        return next(field for field in catalog[kind][1] if "." not in field)
    return {"steps": "count", "heart-rate": "beatsPerMinute"}.get(kind, "value")


def random_payload(kind: str, rng) -> dict:
    anchor = MIDNIGHT + timedelta(hours=rng.choice([0, 1, 9, 23]))
    payload: dict = {}
    if rng.random() < 0.8:
        payload[_measurement(kind)] = rng.choice([1, 55, 120])
    if rng.random() < 0.5:
        payload["date"] = str(rng.choice([DAY, DAY + timedelta(days=7), DAY - timedelta(days=1)]))
    shape = rng.choice(["none", "start", "end", "normal", "zero", "reversed", "far"])
    deltas = {
        "normal": timedelta(hours=1),
        "zero": timedelta(0),
        "reversed": -timedelta(days=7),
        "far": -timedelta(days=800),
    }
    if shape == "start":
        payload["interval"] = {"startTime": iso(anchor)}
    elif shape == "end":
        payload["interval"] = {"endTime": iso(anchor)}
    elif shape in deltas:
        end = anchor + deltas[shape]
        payload["interval"] = {"startTime": iso(anchor), "endTime": iso(end)}
    if kind == "exercise" and rng.random() < 0.7:
        payload |= {"activeDuration": "60s", "metricsSummary": {"caloriesKcal": 10}}
    return payload


def tried_reads(kind: str) -> list[dict]:
    from app.services.interpretation.canonical_daily import DAILY_FIELDS
    from app.services.interpretation.interpretation_measures import PHYSIOLOGY, QUANTITIES

    metric = {k: m for k, (m, _, _) in DAILY_FIELDS.items()} | {
        "steps": "steps",
        "sleep": "sleep_seconds",
    }
    reads = []
    if kind in metric:
        reads += [{"action": "daily"}, {"action": "baseline", "metric": metric[kind]}]
    if kind == "sleep":
        reads += [{"action": "sleep", "basis": "selected"}]
    if kind in ("steps", "heart-rate"):
        reads.append({"action": "intraday", "data_type": kind})
    if kind == "exercise":
        reads.append({"action": "sessions"})
    if kind in PHYSIOLOGY:
        reads.append({"action": "physiology", "data_type": kind})
    if kind in QUANTITIES:
        reads.append({"action": "longitudinal", "data_type": kind})
    return reads


def tried_windows(row) -> list[tuple[str, date, date]]:
    from app.core.records import RecordType
    from app.core.timeutil import as_utc
    from app.parsers.common import parse_date, payload_for

    days = {as_utc(v).date() for v in (row.source_start_time, row.source_end_time) if v}
    stated = parse_date(payload_for(RecordType(row.data_type), row.raw_json).get("date"))
    days |= {stated} if stated else set()
    windows = set()
    for day in days:
        if not date(2000, 1, 1) <= day <= date(2100, 1, 1):
            continue
        for zone in ("UTC", "Etc/GMT-14", "Etc/GMT+12"):
            windows.add((zone, day, day))
        windows |= {("UTC", day - timedelta(days=6), day), ("UTC", day, day + timedelta(days=6))}
    if not windows:
        # A row with no usable date still gets reads around the
        # generator's anchor day, so no case passes without reading anything.
        windows = {("UTC", DAY, DAY), ("UTC", DAY - timedelta(days=6), DAY + timedelta(days=6))}
    return sorted(windows)


async def quarantine_normalized(sessions, name: str, rng) -> list[str]:
    """Quarantine the normalized row(s) of ``name`` in a random choice of normalized tables."""
    from sqlalchemy import update

    from app.db.base import Base
    from app.models.eligibility import NORMALIZED_TABLES

    chosen = [table for table in sorted(NORMALIZED_TABLES) if rng.random() < 0.6]
    async with sessions.begin() as session:
        for table_name in chosen:
            table = Base.metadata.tables[table_name]
            await session.execute(
                update(table)
                .where(table.c.google_data_point_id == name)
                .values(is_quarantined=True)
            )
    return chosen


async def random_states(sessions, kind: str, name: str, rng) -> list[str]:
    """Random raw quarantine, source deletion, normalized quarantine and supersession (by a holder
    that is itself live, deleted or quarantined) on the invented row."""
    from sqlalchemy import select, update

    from app.models.identity_tables import RawHealthDataSupersession
    from app.models.state import RawHealthData

    states = []
    if rng.random() < 0.3:
        states.append("normalized quarantined")
        await quarantine_normalized(sessions, name, rng)
    async with sessions.begin() as session:
        row = (
            await session.execute(
                select(RawHealthData).where(RawHealthData.google_data_point_id == name)
            )
        ).scalar_one()
        if rng.random() < 0.2:
            states.append("raw quarantined")
            row.is_quarantined = True
        if rng.random() < 0.15:
            states.append("raw deleted")
            row.source_deleted_at = MIDNIGHT
    if rng.random() < 0.3:
        holder_name = "users/me/dataPoints/holder"
        await store(
            sessions, kind, point(kind, "h", random_payload(kind, rng)) | {"name": holder_name}
        )
        async with sessions.begin() as session:
            holder = (
                await session.execute(
                    select(RawHealthData).where(RawHealthData.google_data_point_id == holder_name)
                )
            ).scalar_one()
            session.add(
                RawHealthDataSupersession(
                    old_raw_id=row.id,
                    new_raw_id=holder.id,
                    data_type=kind,
                    old_google_data_point_id=name,
                    new_google_data_point_id=holder_name,
                    reason="duplicate",
                    old_fingerprint="a" * 64,
                    new_fingerprint="a" * 64,
                    same_reading=False,
                    new_payload_hash=holder.payload_hash,
                )
            )
            fate = rng.choice(["live", "deleted", "quarantined"])
            states.append(f"superseded by a {fate} holder")
            if fate == "deleted":
                await session.execute(
                    update(RawHealthData)
                    .where(RawHealthData.id == holder.id)
                    .values(source_deleted_at=MIDNIGHT)
                )
            elif fate == "quarantined":
                await session.execute(
                    update(RawHealthData)
                    .where(RawHealthData.id == holder.id)
                    .values(is_quarantined=True)
                )
    return states


@pytest.mark.timeout(300)
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("kind", sorted(RECORD_DATA_TYPES))
async def test_any_read_refusing_for_a_form_implies_exit_1(sessions, kind, seed):
    from random import Random

    from sqlalchemy import select

    from app.models.state import RawHealthData
    from app.services.umay.selection_readiness import selection_form_counts

    rng = Random(f"round 7 {kind} {seed}")
    name = "".join(rng.choice("0123456789abcdef") for _ in range(64))
    if rng.random() < 0.4:  # an earlier version, then a correction under the same name
        # The earlier version has only a start (an interval type then normalizes into
        # scalar_metrics, the review's case); its normalized rows may be quarantined.
        earlier = random_payload(kind, rng) | {"interval": {"startTime": iso(MIDNIGHT)}}
        await store(sessions, kind, point(kind, "x", earlier) | {"name": name})
        await quarantine_normalized(sessions, name, rng)
        corrected = {"startTime": iso(MIDNIGHT), "endTime": iso(MIDNIGHT + timedelta(hours=1))}
        payload = random_payload(kind, rng) | {_measurement(kind): 7, "interval": corrected}
    else:
        payload = random_payload(kind, rng)
    await store(sessions, kind, point(kind, "x", payload) | {"name": name})
    states = await random_states(sessions, kind, name, rng)
    counts = await selection_form_counts(sessions)
    async with sessions() as session:
        rows = (await session.execute(select(RawHealthData))).scalars().all()
    refusals = []
    for row in rows:
        for zone, first, last in tried_windows(row):
            for request in tried_reads(kind):
                window = {"start_date": str(first), "end_date": str(last), "timezone": zone}
                reply = await read_health(sessions, request | window)
                refusals.append(reply.get("code") == "evidence_form_unsupported")
    print(f"GENERATED {kind} {seed} {states}: read refused={any(refusals)} ready={counts.ready}")
    assert refusals, "no read ran: the case would pass vacuously"
    if any(refusals):
        assert not counts.ready


# Round 6: the round-5 review's rows. Round 5 reported "not emitted" (exit 0) for the first two
# while a seven-day ``physiology`` read refused; it credited the same-name pair wrongly; a year-1
# date aborted the scan. None of this can happen when the claim is about forms only.
def vo2(start: datetime, end: datetime) -> dict:
    return {
        "date": str(DAY),
        "vo2Max": 40,
        "interval": {"startTime": iso(start), "endTime": iso(end)},
    }


PHYSIOLOGY_VO2 = [{"action": "physiology", "data_type": "daily-vo2-max"}]


@pytest.mark.parametrize(
    ("payload", "first", "last"),
    [
        (vo2(MIDNIGHT + timedelta(days=5), MIDNIGHT + timedelta(days=5, hours=1)), 0, 6),
        (vo2(MIDNIGHT, MIDNIGHT - timedelta(days=7)), -6, 0),
    ],
    ids=["interval after the payload date", "interval ending a week before"],
)
def test_a_padded_week_read_that_refuses_meets_exit_1(cli_database, payload, first, last):
    seed(cli_database, "daily-vo2-max", payload)

    async def read():
        window = {
            "start_date": str(DAY + timedelta(days=first)),
            "end_date": str(DAY + timedelta(days=last)),
            "timezone": "UTC",
        }
        return await read_health(cli_database, PHYSIOLOGY_VO2[0] | window)

    assert asyncio.run(read())["code"] == "evidence_form_unsupported"
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert "cannot be sent / gönderilemez: daily-vo2-max: bare_digest: 1" in result.stdout


def test_two_types_sharing_one_name_are_both_counted(cli_database):
    kind, payload, _, _ = ROWS["resting heart rate, only an interval end at midnight"]
    seed(cli_database, kind, payload)
    steps = {
        "count": 120,
        "interval": {"startTime": iso(MIDNIGHT), "endTime": iso(MIDNIGHT + timedelta(hours=1))},
    }
    seed(cli_database, "steps", steps)
    [daily] = reads_over(cli_database, [{"action": "daily"}], [DAY])
    assert daily["code"] == "evidence_form_unsupported"
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    for line in (
        "cannot be sent / gönderilemez: daily-resting-heart-rate: bare_digest: 1",
        "cannot be sent / gönderilemez: steps: bare_digest: 1",
    ):
        assert line in result.stdout


def test_a_year_one_date_does_not_abort_the_scan(cli_database):
    seed(cli_database, "daily-vo2-max", {"date": "0001-01-01", "vo2Max": 40})
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert (
        "Live Google record IDs checked / Denetlenen etkin Google kayıt kimliği: 1" in result.stdout
    )
    assert "cannot be sent / gönderilemez: daily-vo2-max: bare_digest: 1" in result.stdout


def test_an_unclassifiable_stored_value_is_counted_unreadable(cli_database, monkeypatch):
    from app.services.umay import selection_readiness

    seed(cli_database, "daily-resting-heart-rate", {"date": str(DAY), "beatsPerMinute": 55}, "a/b")
    real = selection_readiness.form

    def broken(value, forms):
        if value == "a/b":
            raise RuntimeError("synthetic failure")
        return real(value, forms)

    monkeypatch.setattr(selection_readiness, "form", broken)
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert "unreadable / okunamadı: 1" in result.stdout


def test_the_check_only_reads(cli_database, tmp_path):
    """No write statement, no advisory lock, and it works on a read-only database connection."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.services.umay.selection_readiness import selection_form_counts

    seed(cli_database, "daily-resting-heart-rate", {"date": str(DAY), "beatsPerMinute": 55})
    seed(cli_database, "steps", {"count": 5, "interval": {"startTime": iso(MIDNIGHT)}}, "c" * 64)
    statements = []
    engine = cli_database.kw["bind"]

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        result = RUNNER.invoke(cli.app, ["umay-readiness"])
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert result.exit_code == 1 and statements
    for statement in statements:
        head = statement.lstrip().split(None, 1)[0].upper()
        # Reads, and the transaction control of the one read-only snapshot (round 8).
        assert head in {"SELECT", "WITH", "PRAGMA", "BEGIN", "SET"}, statement[:60]
        if head == "PRAGMA":
            assert statement.split()[1].lower().startswith("query_only"), statement
        if head == "SET":
            assert "READ ONLY" in statement.upper(), statement
        assert "advisory" not in statement.lower()
    readonly = create_async_engine(
        f"sqlite+aiosqlite:///file:{tmp_path / 'cli.db'}?mode=ro&uri=true", poolclass=NullPool
    )
    try:
        counts = asyncio.run(selection_form_counts(async_sessionmaker(readonly)))
    finally:
        asyncio.run(readonly.dispose())
    assert counts.checked == 2 and not counts.ready


# Two ways a read refused after the scan said zero.
def test_a_corrected_steps_record_that_a_reader_reads_is_live(cli_database):
    """The first version has no end, so it is normalized into scalar_metrics; only that scalar is
    quarantined. The corrected version (with an end) is live for every steps reader, which probe
    only the steps table, but a filter over all twenty types also probes scalar_metrics and
    called the row inactive. The scan must call it live (the row is eligible for some reader)."""
    from derived_records import T0
    from derived_records import steps as google_steps
    from sqlalchemy import update

    from app.models.health import ScalarMetric

    async def seed_rows():
        first = point("steps", "x", {"count": 5, "interval": {"startTime": T0.isoformat()}})
        await store(cli_database, "steps", first | {"name": H})
        async with cli_database.begin() as session:
            await session.execute(
                update(ScalarMetric).values(is_quarantined=True, quarantine_reason="synthetic")
            )
        await store(cli_database, "steps", google_steps() | {"name": H})

    asyncio.run(seed_rows())
    reads = [{"action": "daily"}, {"action": "intraday", "data_type": "steps"}]
    for reply in reads_over(cli_database, reads, [DAY]):
        assert reply["code"] == "evidence_form_unsupported"
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert (
        "Live Google record IDs checked / Denetlenen etkin Google kayıt kimliği: 1" in result.stdout
    )
    assert "cannot be sent / gönderilemez: steps: bare_digest: 1" in result.stdout


@pytest.mark.parametrize("identifier", [1, 0, -1])
def test_an_apple_row_id_outside_the_direct_bound_is_counted(cli_database, identifier):
    """A direct member is ``raw.apple.<row id>.<digest>``; the selection refuses an id that is not
    positive (archive_evidence.direct_identifier). Such an id needs an explicit insert, which the
    schema allows."""
    from test_apple_readers import BAND, at, quantity

    from app.models.apple import AppleRawRecord
    from app.services.providers.apple_archive import _archive_values
    from app.services.providers.apple_normalize import normalize_records

    async def seed_row():
        item = quantity("RestingHeartRate", 51, "count/min", at(6, day=DAY), source=BAND)
        async with cli_database.begin() as session:
            values = _archive_values(item, None, None, at(7, day=DAY))
            session.add(AppleRawRecord(id=identifier, **values))
            await session.flush()
            await normalize_records(session, [item])

    from support.selection_recipient import keyed_settings

    asyncio.run(seed_row())
    window = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    request = {"action": "daily", **window}
    daily = asyncio.run(read_health(cli_database, request, settings=keyed_settings()))
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    if identifier > 0:
        assert "raw.apple." in str(daily) and result.exit_code == 0, result.output
        return
    assert daily["code"] == "evidence_form_unsupported"
    assert result.exit_code == 1
    assert "cannot be sent / gönderilemez: apple raw records: direct_id_out_of_range: 1" in (
        result.stdout
    )


def test_unreadable_is_unknown_and_not_a_known_refusal(cli_database, monkeypatch):
    from app.cli.archive_commands import READINESS_EXIT_1, READINESS_UNREADABLE
    from app.services.umay import selection_readiness

    seed(cli_database, "daily-resting-heart-rate", {"date": str(DAY), "beatsPerMinute": 55}, "a/b")

    def broken(value, forms):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(selection_readiness, "form", broken)
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert READINESS_UNREADABLE in result.stdout and "unknown" in READINESS_UNREADABLE
    assert "cannot be sent" in READINESS_EXIT_1 and "budget" in READINESS_EXIT_1
    [daily] = reads_over(cli_database, [{"action": "daily"}], [DAY])
    assert "a/b" in str(daily) and "error" not in daily


def test_the_counts_come_from_one_snapshot(cli_database):
    """Between the scan's statements a writer quarantines the only
    unsendable Google row and inserts an Apple row with id 0. Before and after the write there
    is one unsendable id; the scan in between must count one too (one snapshot), not two."""
    from contextlib import asynccontextmanager

    from sqlalchemy import text, update
    from test_apple_readers import BAND, at, quantity

    from app.models.apple import AppleRawRecord
    from app.models.state import RawHealthData
    from app.services.providers.apple_archive import _archive_values
    from app.services.umay.selection_readiness import selection_form_counts

    seed(cli_database, "daily-resting-heart-rate", {"date": str(DAY), "beatsPerMinute": 55})

    async def run():
        async with cli_database() as session:
            assert await session.scalar(text("PRAGMA journal_mode=WAL")) == "wal"

        @asynccontextmanager
        async def interleaved():
            async with cli_database() as scan:
                scalar, first = scan.scalar, [True]

                async def between(*args, **kwargs):
                    if first.pop() if first else False:
                        async with cli_database.begin() as writer:
                            await writer.execute(
                                update(RawHealthData).values(
                                    is_quarantined=True, quarantine_reason="synthetic"
                                )
                            )
                            item = quantity(
                                "RestingHeartRate", 51, "count/min", at(6, day=DAY), source=BAND
                            )
                            values = _archive_values(item, None, None, at(7, day=DAY))
                            writer.add(AppleRawRecord(id=0, **values))
                    return await scalar(*args, **kwargs)

                scan.scalar = between
                yield scan

        totals = []
        for factory in (cli_database, interleaved, cli_database):
            counts = await selection_form_counts(factory)
            totals.append(counts.unsendable.total())
        assert totals == [1, 1, 1]

    asyncio.run(run())
