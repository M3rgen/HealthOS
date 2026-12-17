"""Part I: what the rebuild refuses before writing, or before it delivers a candidate.

Invented values only. A ``--no-derived`` restore is simulated as in test_package_rebuild: the
source's own database, with every derived row deleted except the sole measurements H2 restores.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from derived_records import T0
from sqlalchemy import delete, func, select
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import DERIVED, OPTIONS, _package, _seed

from app.cli.package_rebuild import rebuild_core
from app.core.plugin_sdk import resolve_source_binding
from app.models.health import Steps
from app.models.plugins import InstalledPlugin
from app.services.archive.package.rebuild_normalized import PLUGIN_PROVIDER, RebuildError


async def _restore_sole(sessions, kept):
    """What H2 hands over for a --no-derived package: only the kept sole measurements."""
    async with sessions.begin() as session:
        for name in DERIVED:
            table = Steps.metadata.tables[name]
            statement = delete(table)
            if name == "steps":
                statement = statement.where(table.c.google_data_point_id.not_in(kept))
            await session.execute(statement)


async def _sole_row(sessions, provider, key="synthetic/steps/future"):
    async with sessions.begin() as session:
        session.add(
            Steps(
                google_data_point_id=key,
                provider=provider,
                source_record_id=None,
                start_time=T0 + timedelta(hours=3),
                end_time=T0 + timedelta(hours=3, minutes=1),
                count=Decimal(10),
            )
        )


@pytest.mark.parametrize(
    ("provider", "code"),
    [("FUTURE", "unknown_provider"), (f"{PLUGIN_PROVIDER}absent.owner", "unbound_measurement")],
)
async def test_a_restored_row_of_an_unknown_provider_is_refused_before_writing(
    package_sessions, provider, code
):
    await _seed(package_sessions)
    # A sole row no raw record, reader or plugin binding of this release accounts for: the
    # package keeps it, its proofs include it, and H2 restores it exactly.
    await _sole_row(package_sessions, provider)
    proofs, _ = await _package(package_sessions, derived=False)
    await _restore_sole(package_sessions, ["synthetic/steps/future"])
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    assert (caught.value.code, caught.value.table) == (code, "steps")
    async with package_sessions() as session:
        # Refused before the raw rebuild wrote anything.
        assert await session.scalar(select(func.count()).select_from(Steps)) == 1


async def test_a_restored_plugin_row_of_a_restored_owner_is_still_unbound(package_sessions):
    from app.services.archive.package.rebuild_normalized import unknown_provider

    binding = resolve_source_binding("fixture.owner")
    assert binding.provider.startswith(PLUGIN_PROVIDER)
    await _sole_row(package_sessions, binding.provider)
    async with package_sessions() as session:
        assert await unknown_provider(session) == ("unbound_measurement", "steps")
    async with package_sessions.begin() as session:
        session.add(InstalledPlugin(id="fixture.owner", registry_identity="package-import"))
    async with package_sessions() as session:
        # A restored owner without a ledger row naming this row binds nothing.
        assert await unknown_provider(session) == ("unbound_measurement", "steps")


async def test_rows_a_location_omission_would_hide_are_refused(package_sessions):
    """A location-omitted package proves nothing about route rows; a writer that adds one
    (here a faulty replay hook) must not pass because the comparison filters it out."""
    import fit_factory
    from test_package_options import archive_at
    from test_package_rebuild import CHECKS, _lines

    from app.cli.package_rebuild import RebuildOptions, proofs_from
    from app.models.garmin_tracks import GarminTrack
    from app.services.archive.package import export
    from app.services.providers import garmin_tracks

    archive = await archive_at(
        package_sessions, export.ExportOptions(omit_gps_files_and_tracks=True), CHECKS
    )
    proofs = proofs_from(_lines(archive), derived=True, omit_location=True)

    async def replay(sessions):
        async with sessions.begin() as session:
            await garmin_tracks.project_track(session, fit_factory.activity())

    with pytest.raises(RebuildError) as caught:
        await rebuild_core(
            package_sessions,
            proofs,
            lambda: iter(()),
            RebuildOptions(device="Garmin", plugin_replay=replay),
        )
    assert (caught.value.code, caught.value.table) == ("omitted_rows", "garmin_tracks")
    async with package_sessions() as session:
        assert (await session.scalars(select(GarminTrack))).one()


@pytest.mark.parametrize("held_for", [0, 3])
async def test_a_lost_reservation_stops_the_rebuild_before_its_next_transaction(
    package_sessions, held_for
):
    from test_package_rebuild import _empty_candidate

    from app.models.derived import DerivedDay

    await _seed(package_sessions)
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    checks = []

    def alive():
        checks.append(1)
        return len(checks) <= held_for

    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS, alive=alive)
    assert caught.value.code == "lock_lost"
    assert len(checks) == held_for + 1
    async with package_sessions() as session:
        # Stopped long before the day builds; nothing ran after the failed check.
        assert not await session.scalar(select(func.count()).select_from(DerivedDay))
    # Without the check (K's composition passes it) the same rebuild completes.
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    assert report.days == 1


class _DriverError(Exception):
    """An invented driver error carrying both engines' constraint codes."""

    def __init__(self, sqlstate, sqlite_errorname):
        super().__init__("synthetic")
        self.sqlstate = sqlstate
        self.sqlite_errorname = sqlite_errorname


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("unique", "normalized_collision"),
        ("check", "normalized_write"),
        ("permission", "normalized_write"),
    ],
)
async def test_a_failed_normalized_write_is_named_by_its_kind(
    package_sessions, monkeypatch, failure, code
):
    from sqlalchemy.exc import IntegrityError, ProgrammingError
    from test_package_rebuild import _empty_candidate

    from app.services.archive.package import rebuild_normalized

    await _seed(package_sessions)
    proofs, _ = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    errors = {
        "unique": IntegrityError("INSERT", {}, _DriverError("23505", "SQLITE_CONSTRAINT_UNIQUE")),
        "check": IntegrityError("INSERT", {}, _DriverError("23514", "SQLITE_CONSTRAINT_CHECK")),
        "permission": ProgrammingError("INSERT", {}, _DriverError("42501", None)),
    }

    async def refuse(*_args):
        raise errors[failure]

    monkeypatch.setattr(rebuild_normalized, "write_normalized", refuse)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    # The first table the raw rebuild writes, in name order.
    assert (caught.value.code, caught.value.table) == (code, "resting_heart_rate")


def test_a_stale_key_listed_outside_the_digest_is_never_counted_as_refreshed():
    """A coverage hour whose last record moved away: stale at export, its cells all retired
    (listed outside the digest), absent on the target. It was not refreshed."""
    from test_package_rebuild import _digest_line, _ledger_of

    from app.services.archive.package.rebuild_contract import DERIVED_DIGESTS, REBUILD_KEYS
    from app.services.archive.package.rebuild_normalized import compare_proofs

    def line(hour, readiness):
        return {
            "table": "coverage_hours",
            "key": {"data_type": "distance", "bucket": f"2026-09-29T{hour:02}:00:00+00:00"},
            "method": "google-coverage/1",
            "source_readiness": readiness,
            "physical": {"source_count": 1, "sources_sha256": "0" * 64},
        }

    retired = _ledger_of(
        (REBUILD_KEYS, line(10, "stale")), (DERIVED_DIGESTS, _digest_line("coverage_hours", 0))
    )
    empty = _ledger_of((DERIVED_DIGESTS, _digest_line("coverage_hours", 0)))
    outcome = compare_proofs(retired, empty)["coverage_hours"]
    assert (outcome.refreshed, outcome.refreshed_uncertain) == (0, 1)
    # A counted stale hour that reads ready now is a refresh, and stays one beside it.
    digest = _digest_line("coverage_hours", 1, "1" * 64)
    both = _ledger_of(
        (REBUILD_KEYS, line(10, "stale")),
        (REBUILD_KEYS, line(11, "stale")),
        (DERIVED_DIGESTS, digest),
    )
    ready = _ledger_of((REBUILD_KEYS, line(11, "ready")), (DERIVED_DIGESTS, digest))
    outcome = compare_proofs(both, ready)["coverage_hours"]
    assert (outcome.refreshed, outcome.refreshed_uncertain) == (1, 1)


async def test_a_restored_plugin_row_needs_its_projection_binding(package_sessions):
    """An owner's presence is not a binding: a restored plugin measurement with no restored
    projection ledger row naming it (kind, normalized key, row, provider) is refused."""
    from test_package_options import _seed_projection
    from test_package_rebuild import _empty_candidate

    await _seed_projection(package_sessions, dependent=False)
    await _empty_candidate(package_sessions)  # the owner's own projection is gone
    await _sole_row(package_sessions, f"{PLUGIN_PROVIDER}fixture.projection", "unbound")
    proofs, _ = await _package(package_sessions, derived=False)
    await _restore_sole(package_sessions, ["unbound"])
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("unbound_measurement", "steps")


async def test_a_restored_plugin_row_with_its_binding_is_kept(package_sessions):
    from test_package_options import _seed_projection

    from app.models.health import ExerciseSession
    from app.services.archive.package.rebuild_normalized import unknown_provider

    await _seed_projection(package_sessions, dependent=False)
    async with package_sessions() as session:
        assert (
            (await session.scalars(select(ExerciseSession)))
            .one()
            .provider.startswith(PLUGIN_PROVIDER)
        )
        # The host writer's row with its ledger: a bound, replayable plugin measurement.
        assert await unknown_provider(session) is None


class _Reservation:
    def __init__(self):
        self.held = True

    def holds(self):
        return self.held


@pytest.fixture
def wrapper(monkeypatch):
    """``rebuild_candidate`` with every database step replaced: only its control flow runs."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app.cli import package_rebuild

    calls = []
    loaded = SimpleNamespace(
        package=None,
        candidate=SimpleNamespace(role="r"),
        reservation=_Reservation(),
        head={},
        source=None,
    )
    proofs = SimpleNamespace(derived=True, close=lambda: None)
    patches = {
        "read_proofs": lambda _package: proofs,
        "owner_connection": lambda _candidate: nullcontext(object()),
        "keep_images": lambda *_a: calls.append("keep_images"),
        "isolate": lambda *_a: calls.append("isolate"),
        "release": lambda *_a: calls.append("release"),
        "images_unchanged": lambda *_a: True,
        "drop_images": lambda *_a: calls.append("drop_images"),
        "head_parity": lambda *_a, **_k: {},
    }
    for name, value in patches.items():
        monkeypatch.setattr(package_rebuild, name, value)

    async def rebuild_on(*_args):
        calls.append("rebuild")
        return SimpleNamespace()

    monkeypatch.setattr(package_rebuild, "_rebuild_on", rebuild_on)
    return package_rebuild, loaded, calls


def test_a_reservation_lost_while_images_are_kept_grants_nothing(wrapper, monkeypatch):
    package_rebuild, loaded, calls = wrapper

    def keep(*_args):
        calls.append("keep_images")
        loaded.reservation.held = False

    monkeypatch.setattr(package_rebuild, "keep_images", keep)
    with pytest.raises(RebuildError) as caught:
        package_rebuild.rebuild_candidate(loaded, OPTIONS)
    assert caught.value.code == "lock_lost"
    assert "isolate" not in calls and "rebuild" not in calls


@pytest.mark.parametrize(
    ("raised", "code"),
    [("lock_lost", "lock_lost"), ("readback", "archive_changed"), ("decode", "rebuild")],
)
def test_the_readback_failure_keeps_its_name(wrapper, monkeypatch, raised, code):
    from app.services.archive.package.load import LoadError
    from scripts.package_target import TargetRefusal

    package_rebuild, loaded, _calls = wrapper

    def parity(*_args, **_kwargs):
        raise TargetRefusal(raised) if raised == "lock_lost" else LoadError(raised)

    monkeypatch.setattr(package_rebuild, "head_parity", parity)
    with pytest.raises(RebuildError) as caught:
        package_rebuild.rebuild_candidate(loaded, OPTIONS)
    assert caught.value.code == code


async def test_a_count_mismatch_is_not_called_a_collision(package_sessions, monkeypatch):
    """Rows the writer reports but that never land (here a writer that writes nothing) are a
    count mismatch, not a collision; a collision is found where it arises."""
    from test_package_rebuild import _empty_candidate

    from app.services.archive.package import rebuild_normalized

    await _seed(package_sessions)
    await _empty_candidate(package_sessions)

    async def nothing(*_args):
        return None

    monkeypatch.setattr(rebuild_normalized, "write_normalized", nothing)
    with pytest.raises(RebuildError) as caught:
        await rebuild_normalized.rebuild_raw_measurements(package_sessions)
    assert caught.value.code == "normalized_count"


async def test_two_rows_of_one_page_with_one_key_are_a_collision_before_writing(
    package_sessions,
):
    from app.models.health import Steps
    from app.services.archive.package import rebuild_normalized

    work = rebuild_normalized._RawPass(package_sessions, derived=False)
    row = {"google_data_point_id": "synthetic/steps/twice", "count": Decimal(1)}
    async with package_sessions.begin() as session:
        with pytest.raises(RebuildError) as caught:
            await work.write(session, {Steps: [row, dict(row)]})
    assert (caught.value.code, caught.value.table) == ("normalized_collision", "steps")


async def test_a_restored_apple_sole_row_keeps_the_daily_steps(package_sessions):
    """A --no-derived restore keeps a sole Apple step projection with no raw record and no
    source ID; the daily read of its day, with a later export, still sums both."""
    from test_daily_replay_determinism import check_apple_steps_with_a_null_source_record

    await check_apple_steps_with_a_null_source_record(package_sessions, "restored-sole")
