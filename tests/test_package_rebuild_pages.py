"""Part I: one rebuild page mixing Google and FIT rows of one table restores both exactly.

Invented values only. The shared normalized writer (also the ingestion path's) must keep each
row's own columns: a FIT row supplies its provider and source key, a Google row leaves both to
the table's defaults.
"""

from datetime import timedelta
from decimal import Decimal

import fit_factory
import pytest
from derived_records import T0, store
from interpretation_records import exercise
from sqlalchemy import delete, select
from test_heart_corrections import heart
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS, _empty_candidate, _package

from app.cli.package_rebuild import quarantine_marks, rebuild_core
from app.core.providers import FIT, GARMIN, GOOGLE
from app.models.health import ExerciseSession, HeartRate
from app.services.archive.storage import write_normalized
from app.services.providers.fit_import import import_fit_bytes

MODELS = {"heart-rate": HeartRate, "exercise": ExerciseSession}


def _heart_row(key, provider=None):
    row = {
        "google_data_point_id": key,
        "device": None,
        "source_timezone": None,
        "timestamp": T0 + timedelta(minutes=len(key)),
        "bpm": Decimal(61),
        "motion_context": None,
    }
    if provider is not None:
        row.update(provider=provider, source_record_id=f"fit:invented/{key}")
    return row


@pytest.mark.parametrize("fit_first", [True, False])
async def test_the_shared_writer_keeps_each_rows_own_columns(package_sessions, fit_first):
    rows = [_heart_row("google-point"), _heart_row("fit-point", FIT)]
    if fit_first:
        rows.reverse()
    async with package_sessions.begin() as session:
        await write_normalized(session, HeartRate, rows)
    async with package_sessions() as session:
        stored = dict(
            (key, (provider, source))
            for key, provider, source in await session.execute(
                select(
                    HeartRate.google_data_point_id, HeartRate.provider, HeartRate.source_record_id
                )
            )
        )
    assert stored == {
        "google-point": (GOOGLE, None),
        "fit-point": (FIT, "fit:invented/fit-point"),
    }


async def _providers(sessions, model):
    async with sessions() as session:
        return sorted(
            (provider, source is not None)
            for provider, source in await session.execute(
                select(model.provider, model.source_record_id)
            )
        )


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("name", ["000", "zzz"])
@pytest.mark.parametrize("kind", ["heart-rate", "exercise"])
async def test_a_page_of_google_and_fit_rows_restores_both(package_sessions, kind, name, derived):
    """``000`` sorts the Google row before the FIT rows of its page, ``zzz`` after them."""
    async with package_sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
    record = heart("one", at=T0, beatsPerMinute=71) if kind == "heart-rate" else exercise("one")
    await store(package_sessions, kind, record | {"name": name})
    model = MODELS[kind]
    source = await _providers(package_sessions, model)
    # The file's rows carry the file's provider (GARMIN for this Garmin-made file) and a
    # source key; the Google row the table's defaults.
    assert {provider for provider, _ in source} == {GARMIN, GOOGLE}
    assert (GARMIN, True) in source and (GOOGLE, False) in source
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.tables[model.__tablename__].keys == len(source)
    assert await _providers(package_sessions, model) == source


@pytest.mark.parametrize("batch", [1, 2, 500])
async def test_shared_keys_are_found_page_by_page(package_sessions, monkeypatch, batch):
    """Records sharing a key are found by probing each page's keys, never by holding a key
    list of the whole archive; a group spanning pages is handled once."""
    from test_package_rebuild import DERIVED, _seed_shared_key

    from app.models.health import Steps
    from app.services.archive.package import rebuild_normalized

    await _seed_shared_key(package_sessions)
    async with package_sessions.begin() as session:
        for name in DERIVED:
            table = Steps.metadata.tables[name]
            statement = delete(table)
            if name == "vo2_max":
                # What H2 restores from a --no-derived package: the stored winner.
                statement = statement.where(table.c.google_data_point_id != "synthetic/shared")
            await session.execute(statement)
    probed, real = [], rebuild_normalized._shared_groups

    async def probe(session, rows, known):
        probed.append(len(rows))
        return await real(session, rows, known)

    monkeypatch.setattr(rebuild_normalized, "_shared_groups", probe)
    result = await rebuild_normalized.rebuild_raw_measurements(
        package_sessions, derived=False, batch=batch
    )
    assert probed and max(probed) <= batch
    assert (
        result.kept_records["vo2_max"] == 2
        and result.kept_rows["vo2_max"] == 1
        and result.rebuilt.get("vo2_max", 0) == 0
    )
    assert result.rebuilt["steps"] == 2
