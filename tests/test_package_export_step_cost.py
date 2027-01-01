"""The export path as before the validity changes, so part I's rebuild work changes nothing there:
the proof statements for step hours a step longer than 31 days reaches, the bytes of a fixed
archive in both modes (both measured on a `git archive` of dev with this file), and the memory
of proving a wide step packet. Invented values only; PostgreSQL, where step packets exist."""

from datetime import timedelta

import pytest
from derived_records import T0, steps, store
from support.g_zip_roundtrip import before_0064, before_weight_index, read_context_v1, with_manifest
from support.pg_backend import BACKEND
from test_package_export import capture_sql
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions

from app.cli.package_checks import CACHE_READERS
from app.google_health.data_types import REGISTRY
from app.services.archive.package import export
from app.services.providers import package_replay_inputs
from app.services.readers import step_maintenance

pytestmark = pytest.mark.skipif(
    BACKEND != "postgres", reason="step packets exist where their triggers do"
)
EVENING = T0 + timedelta(hours=18)
# Measured on the previous state with this test file.
DEV_STATEMENTS = {0: 28, 3: 36}


async def _evenings(sessions, hours):
    """``hours`` consecutive hours, each with a short step, all reached by one 32-day step."""
    records = [
        steps(
            f"short-{n}",
            10,
            EVENING + timedelta(hours=n, minutes=10),
            EVENING + timedelta(hours=n, minutes=20),
        )
        for n in range(hours)
    ]
    start = EVENING + timedelta(minutes=45)
    if hours:
        records.append(steps("long", 6000, start, start + timedelta(days=32)))
    else:
        records.append(steps("walk", 300, start, start + timedelta(minutes=5)))
    await store(sessions, "steps", *records)
    await step_maintenance.refresh_step_hours(sessions, budget=30)


@pytest.mark.parametrize("hours", sorted(DEV_STATEMENTS))
async def test_wide_step_hours_cost_the_export_what_they_cost_on_dev(package_sessions, hours):
    await _evenings(package_sessions, hours)
    adapters = package_replay_inputs.replay_adapters(CACHE_READERS)
    async with package_sessions() as session:
        statements = capture_sql(session)
        rows = export.derived_proofs(session, export.ExportOptions(), adapters)
        async for _member, row in rows:
            async for _chunk in row.chunks():
                pass
    print("STATEMENTS", hours, len(statements))
    assert len(statements) == DEV_STATEMENTS[hours]


# --- Memory: a wide step packet (round 10) -------------------------------------------------

WIDE_ENTRIES = 1200
WIDE_FIELD = 8192  # bytes of an invented extra field in each step document


async def _wide_hour(sessions):
    """One hour holding ``WIDE_ENTRIES`` short steps, each document ~8 KiB: a ~10 MiB packet."""
    records = []
    for n in range(WIDE_ENTRIES):
        at = EVENING + timedelta(seconds=2 * n)
        record = steps(f"wide-{n:04d}", 1, at, at + timedelta(seconds=1))
        record[REGISTRY["steps"].json_key]["note"] = "z" * WIDE_FIELD
        records.append(record)
    await store(sessions, "steps", *records)
    await step_maintenance.refresh_step_hours(sessions, budget=60)


async def _peak(run):
    import tracemalloc

    tracemalloc.start()
    try:
        await run()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


async def test_a_wide_step_packet_is_proven_without_holding_it(package_sessions):
    """The export's proof of the hour and the rebuild's content check of its packet decode one
    entry at a time: neither holds the ~10 MiB packet (dev's proof peak: about 2.2 MB)."""
    from sqlalchemy import Text, cast, func, select

    from app.models.step_projection import StepHour

    await _wide_hour(package_sessions)
    async with package_sessions() as session:
        wide = select(func.octet_length(cast(StepHour.samples, Text)))
        size = await session.scalar(wide.where(StepHour.bucket == EVENING))
    assert size > 10_000_000
    adapters = package_replay_inputs.replay_adapters(CACHE_READERS)

    async def proofs():
        async with package_sessions() as session:
            stream = export.derived_proofs(session, export.ExportOptions(), adapters)
            async for _member, row in stream:
                async for _chunk in row.chunks():
                    pass

    async def content():
        async with package_sessions() as session:
            assert await package_replay_inputs.step_packet_matches_raw(
                session, EVENING, CACHE_READERS
            )

    for run in (proofs, content):
        assert await _peak(run) < size // 2, run.__name__


# --- Bytes: a fixed archive exports what dev exports (round 10) ------------------------------

FIXED = T0 + timedelta(days=2)
# The application version the ZIP and manifest pins below were measured under: MANIFEST.json
# names the running version, which a release bump changes in every package.
MEASURED_VERSION = "0.3.0.1"
# The SHA-256 of the archive below exported at the previous state (a `git archive` of it, with this
# test file), per mode. Kept as the parent control: the current bytes with the three reviewed
# manifest fields below put back must be exactly these (reproduced again on that state with this
# test file on PostgreSQL 17.10, 15 December 2026, unit G part Hz).
DEV_ZIP_SHA256 = {
    True: "49e6968f1bf33d1d2c6708e6e775dab8a25545fe3505fd5a424ab271fb828575",
    False: "1ff4742005f030833970b7a65ef82f47584474251f1d9860ceca7c1a1471b2a5",
}
# The same archive exported before the index (measured again for migrations 0064 and 0065,
# PostgreSQL 17.10). They move the head, and 0064 adds the empty archive_redactions to the
# manifest and to schema/tables.json; before_0064 takes exactly that back. Every other member is
# byte-identical to dev's, ZIP headers, order and compression included, and the manifest then
# differs in exactly three fields, each with its cause:
# - application.alembic_heads 0062 -> 20261213_0063_daily_validity: migration 0063;
# - excluded gains google_summary_discordant_days (operational): F part B's sparse civil-day
#   index of Google summaries, classified;
# - read_context.methods.daily dashboard_selected_days/1 -> /2: unit G part Pd, the package
#   declares the validity programme's daily values.
# Reversing the third alone gives the parent join's bytes.
CURRENT_ZIP_SHA256 = {
    True: "6c800a14fc8e5949e17aaba540fc3918d86a7d5441a956520cbea0c4141aa65d",
    False: "348a1a1c9165e4e063bbfbec3d632e8c2183304dbcc4e022a6504b0e88226ab4",
}


def _as_dev_wrote(manifest):
    """Put back the three reviewed manifest fields that moved since the previous state."""
    read_context_v1(manifest)
    assert manifest["application"]["alembic_heads"] == ["20261213_0063_daily_validity"]
    manifest["application"]["alembic_heads"] = ["20261211_0062_plugin_no_replace"]
    [index] = [
        i
        for i, entry in enumerate(manifest["excluded"])
        if entry["name"] == "google_summary_discordant_days"
    ]
    entry = manifest["excluded"].pop(index)
    assert entry == {
        "class": "operational",
        "name": "google_summary_discordant_days",
        "reason": "Installation and runtime state / Kurulum ve çalışma durumu",
    }


async def _fixed_archive(sessions):
    """A pulse, a short step and a 32-day step whose hours the full-hour read takes from raw,
    written with fixed identifiers and clock values (the storage path draws both at random
    and from the clock), then the projections filled."""
    import uuid

    from sqlalchemy import insert
    from test_heart_corrections import heart

    from app.core.provenance import current_source
    from app.models.state import RawHealthData
    from app.parsers.common import payload_hash, source_id, temporal
    from app.services.archive.normalization import normalize
    from app.services.readers import heart_maintenance

    short = EVENING + timedelta(minutes=10)
    long = EVENING + timedelta(minutes=45)
    records = (
        ("heart-rate", heart("pulse", T0 + timedelta(minutes=5), beatsPerMinute=63)),
        ("steps", steps("short", 10, short, short + timedelta(minutes=10))),
        ("steps", steps("long", 6000, long, long + timedelta(days=32))),
    )
    clock = {"created_at": FIXED, "updated_at": FIXED}
    async with sessions.begin() as session:
        for kind, record in records:
            spec = REGISTRY[kind]
            name = source_id(spec, record)
            start, end, zone = temporal(spec, record)
            identity = uuid.uuid5(uuid.NAMESPACE_URL, f"{kind}/{name}")
            raw = {
                "id": identity,
                "google_data_point_id": name,
                "data_type": spec.name,
                "source_start_time": start,
                "source_end_time": end,
                "source_timezone": zone,
                "raw_json": record,
                "payload_hash": payload_hash(record),
                "first_seen_at": FIXED,
                "last_seen_at": FIXED,
                "payload_received_at": FIXED,
                "payload_source": current_source(),
            }
            await session.execute(insert(RawHealthData).values(**raw, **clock))
            normalized = normalize(spec, record)
            assert normalized is not None
            values = {**normalized.values, "google_data_point_id": name, **clock}
            values["id"] = uuid.uuid5(uuid.NAMESPACE_URL, f"normalized/{kind}/{name}")
            await session.execute(insert(normalized.model).values(**values))
    await heart_maintenance.backfill_heart_hours(sessions)
    await step_maintenance.refresh_step_hours(sessions, budget=30)


@pytest.mark.parametrize("derived", [True, False])
async def test_a_fixed_archive_exports_the_bytes_dev_exports(
    tmp_path, package_sessions, monkeypatch, derived
):
    import hashlib

    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.db.dialect import PostgreSQL

    async def fixed_clock(_self, _session):
        return FIXED

    monkeypatch.setattr(PostgreSQL, "archive_snapshot_time", fixed_clock)
    monkeypatch.setattr(export, "app_version", lambda: MEASURED_VERSION)
    await _fixed_archive(package_sessions)
    path = tmp_path / "fixed.zip"
    async with package_sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session,
                file,
                export.ExportOptions(derived=derived),
                daily_checks(Settings(_env_file=None), timezone="UTC"),
            )
    written = before_weight_index(path.read_bytes())
    assert hashlib.sha256(written).hexdigest() == CURRENT_ZIP_SHA256[derived]
    assert (
        hashlib.sha256(with_manifest(before_0064(written), _as_dev_wrote)).hexdigest()
        == (DEV_ZIP_SHA256[derived])
    )


# --- The previous release's own package at the gate (unit G L4, review round 1) -------------

# The SHA-256 of MANIFEST.json in the previous state's export of the fixed archive, per mode: the
# trusted original digests of a genuine 0062 /1 package. Read from the original dev ZIPs
# (the two digests above) and equal to the digests of the reversed copies below.
DEV_MANIFEST_SHA256 = {
    True: "80bc908af9a11aa459e402ff1f0ab767bfaf8279eb3ed100a55cc334b1be2c8e",
    False: "cdc700f7b6116962b2b471c89a466537d75a4003e546aac94abab6a0d757e64c",
}


@pytest.mark.parametrize("pin", ["original", "wrong"])
@pytest.mark.parametrize("derived", [True, False], ids=["full", "slim"])
async def test_previous_release_package_is_refused_before_any_target(
    tmp_path, package_sessions, monkeypatch, derived, pin
):
    """dev's genuine 0062 /1 package of the fixed archive, recovered byte for byte (its ZIP
    digest is dev's pin): the verifier accepts it with its original manifest digest, the
    loader refuses it before any reservation or connection, and leaves no trace."""
    import hashlib
    import io
    import json
    from typing import cast
    from unittest.mock import Mock
    from zipfile import ZipFile

    import psycopg

    from app.cli import package_load, package_preflight
    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.db.dialect import PostgreSQL
    from app.services.archive.package.admission import PreflightError
    from scripts import verify_package as verifier
    from scripts.package_target import OfflineInstallation

    async def fixed_clock(_self, _session):
        return FIXED

    monkeypatch.setattr(PostgreSQL, "archive_snapshot_time", fixed_clock)
    monkeypatch.setattr(export, "app_version", lambda: MEASURED_VERSION)
    await _fixed_archive(package_sessions)
    current = io.BytesIO()
    async with package_sessions() as session:
        await export.export_snapshot(
            session,
            current,
            export.ExportOptions(derived=derived),
            daily_checks(Settings(_env_file=None), timezone="UTC"),
        )
    previous = with_manifest(before_0064(before_weight_index(current.getvalue())), _as_dev_wrote)
    assert hashlib.sha256(previous).hexdigest() == DEV_ZIP_SHA256[derived]
    with ZipFile(io.BytesIO(previous)) as archive:
        manifest_bytes = archive.read("MANIFEST.json")
    manifest = json.loads(manifest_bytes)
    assert hashlib.sha256(manifest_bytes).hexdigest() == DEV_MANIFEST_SHA256[derived]
    assert manifest["application"]["alembic_heads"] == ["20261211_0062_plugin_no_replace"]
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/1"
    path = tmp_path / "previous.zip"
    path.write_bytes(previous)
    expected = DEV_MANIFEST_SHA256[derived] if pin == "original" else "0" * 64
    if pin == "original":
        verified = verifier.verify_package(path, expected)
        assert verified.manifest_sha256 == expected and verified.derived is derived
    else:
        with pytest.raises(verifier.VerificationError) as structural:
            verifier.verify_package(path, expected)
        assert structural.value.code == "manifest_digest"
    reservation = Mock(side_effect=AssertionError("reservation reached"))
    connection = Mock(side_effect=AssertionError("database connection opened"))
    monkeypatch.setattr(package_preflight, "reserve_target", reservation)
    monkeypatch.setattr(psycopg, "connect", connection)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    with pytest.raises(PreflightError) as refused:
        with package_load.loaded_candidate(
            path,
            cast("OfflineInstallation", object()),
            scratch,
            expected_manifest_sha256=expected,
        ):
            pytest.fail("the previous release's package reached a candidate")
    assert refused.value.code == ("replay_unsupported" if pin == "original" else "manifest_digest")
    reservation.assert_not_called()
    connection.assert_not_called()
    assert not list(scratch.iterdir())
    assert path.read_bytes() == previous
