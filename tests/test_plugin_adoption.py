from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from support.plugin_adoption import (
    ADAPTER,
    BINDING,
    IMPORT,
    PAYLOAD,
    RECORD,
    SOURCE,
    insert_old_record,
    legacy_rows,
    seed_retained_archive,
)
from support.plugin_adoption import (
    BODY as LEGACY_BODY,
)
from support.plugin_adoption import (
    receipt as legacy_id,
)
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_archive import raw_record, seed_plugins

from app.core.config import get_settings
from app.core.plugin_types import JsonValue, LegacySourceBinding, RawRecord
from app.models.plugin_archive import (
    PluginLegacyArchive,
    PluginObservation,
    PluginPayload,
    PluginRecord,
)
from app.models.plugins import InstalledPlugin
from app.services.archive.plugin_adoption import adopt_legacy_archive, content_hash
from app.services.archive.plugin_payloads import Observation, PluginArchiveError, append_observation
from app.services.archive.plugin_records import ArchiveContext, PluginArchive

LEGACY_RECORD: RawRecord = raw_record("same", {"value": 7})
LEGACY_VERSION = content_hash(LEGACY_RECORD["body"])


@dataclass
class SessionTransaction:
    session: AsyncSession

    async def execute(self, statement: str, parameters: Mapping[str, JsonValue]) -> Any:
        return await self.session.execute(text(statement), dict(parameters))


def transaction_session(transaction):
    assert isinstance(transaction, SessionTransaction)
    return transaction.session


async def read_replay(archive, sessions, *, page_size=1):
    async with sessions.begin() as session:
        return [
            row
            async for page in archive.replay(
                "quantity",
                since="2026-01-01",
                transaction=SessionTransaction(session),
                page_size=page_size,
            )
            for row in page
        ]


@pytest.fixture(params=[False, True], ids=["clean", "upgraded"])
async def adoption_database(tmp_path, monkeypatch, request):
    path = tmp_path / "adopt.sqlite"
    url = f"sqlite:///{path}"
    engine = create_engine(url)
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    historical = request.param
    if historical:
        with engine.begin() as connection:
            seed_retained_archive(connection)
    command.upgrade(Config("alembic.ini"), "head")
    asynchronous = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(asynchronous, expire_on_commit=False)
    await seed_plugins(sessions, BINDING.plugin_id)
    try:
        yield historical, engine, sessions
    finally:
        await asynchronous.dispose()
        engine.dispose()
        get_settings.cache_clear()


async def test_adoption_retains_evidence_and_uses_original_identity_on_retry(
    adoption_database, capacity
):
    historical, engine, sessions = adoption_database
    before = None
    if historical:
        with engine.connect() as connection:
            before = legacy_rows(connection)
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, BINDING, ADAPTER if historical else None)
        assert (legacy is not None) == historical
    archive = PluginArchive(
        sessions,
        BINDING,
        capacity(),
        legacy=legacy,
        context=ArchiveContext(transaction_session=transaction_session),
    )
    record: RawRecord = {**LEGACY_RECORD, "channel": "delivery"}
    payload = await archive.append_payload(
        LEGACY_BODY, media_type="application/json", channel="delivery"
    )
    (first,) = await archive.append_records([record])
    (duplicate,) = await archive.append_records([record])
    assert first.id == duplicate.id
    assert duplicate.duplicate and first.duplicate == historical
    assert first.content_hash == LEGACY_VERSION
    assert payload.sha256 == sha256(LEGACY_BODY).hexdigest()
    async with sessions.begin() as session:
        await adopt_legacy_archive(session, BINDING, ADAPTER if historical else None)
        installation = await session.get(InstalledPlugin, BINDING.plugin_id)
        assert installation is not None
        installation.enabled = False
        installation.state = "disabled"
    replay = await read_replay(archive, sessions)
    assert len(replay) == (2 if historical else 1)
    observed = next(row for row in replay if row["key"] == "same")
    assert observed["record_id"] == first.id and observed["content_hash"] == LEGACY_VERSION
    assert (observed["provider"], observed["source"]) == (BINDING.provider, BINDING.source_code)
    async with sessions() as session:
        count = select(func.count())
        assert await session.scalar(count.select_from(PluginRecord)) == int(not historical)
        assert await session.scalar(count.select_from(PluginPayload)) == int(not historical)
        assert await session.scalar(count.select_from(PluginLegacyArchive)) == (
            5 if historical else 0
        )
        if legacy is not None:
            assert payload.id == legacy_id(PAYLOAD, 1)
            raw = await legacy.entry(session, "record", first.id)
            nullable = await legacy.entry(session, "record", legacy_id(RECORD, 2))
            old_payload = await legacy.entry(session, "payload", payload.id)
            receipt = await legacy.entry(session, "import", legacy_id(IMPORT, 1))
            source = await legacy.entry(session, "source", legacy_id(SOURCE, "Synthetic"))
            assert raw is not None and (raw["payload_id"], raw["import_id"]) == (1, 1)
            assert nullable is not None and nullable["payload_id"] is nullable["import_id"] is None
            assert old_payload is not None and old_payload["body"] == LEGACY_BODY
            assert receipt is not None and receipt["summary"] == {"skipped": 1}
            assert source is not None and source["records"] == 2
            assert observed["device"] == {"name": "Synthetic Watch"}
    if historical:
        with engine.connect() as connection:
            assert legacy_rows(connection) == before


async def test_adoption_refuses_unapproved_binding_without_writing_mappings(adoption_database):
    _, _, sessions = adoption_database
    imposter = LegacySourceBinding(
        "example.other", BINDING.provider, BINDING.key_prefix, BINDING.source_code
    )
    async with sessions.begin() as session:
        with pytest.raises(PluginArchiveError, match="archive_legacy_binding"):
            await adopt_legacy_archive(session, imposter, ADAPTER)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginLegacyArchive)) == 0


@pytest.mark.parametrize("adoption_database", [True], indirect=True)
async def test_adopted_receipts_are_channel_scoped_and_reject_foreign_links(
    adoption_database, capacity
):
    from app.core.plugin_sdk import resolve_source_binding

    _, _, sessions = adoption_database
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, BINDING, ADAPTER)
    archive = PluginArchive(sessions, BINDING, capacity(), legacy=legacy)
    delivery = await archive.append_payload(
        LEGACY_BODY, media_type="application/json", channel="delivery"
    )
    default = await archive.append_payload(LEGACY_BODY, media_type="application/json")
    assert delivery.id == legacy_id(PAYLOAD, 1) and default.id != delivery.id
    assert default == await archive.append_payload(LEGACY_BODY, media_type="application/json")

    record = raw_record("new", {"value": 8})
    record["payload_id"] = delivery.id
    with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
        await archive.append_records([record])
    await seed_plugins(sessions, "example.other")
    other = PluginArchive(sessions, resolve_source_binding("example.other"), capacity())
    record["channel"] = "delivery"
    with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
        await other.append_records([record])
    async with sessions.begin() as session:
        with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
            await append_observation(
                session,
                "example.other",
                "delivery",
                Observation(payload_id=delivery.id),
                legacy=legacy,
            )
        with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
            await append_observation(
                session,
                BINDING.plugin_id,
                "delivery",
                Observation(record_id=delivery.id),
                legacy=legacy,
            )

        other_table = replace(legacy.relations["payload"], table_name="other_packets")
        scoped = replace(legacy, relations=legacy.relations | {"payload": other_table})
        with pytest.raises(PluginArchiveError, match="archive_legacy_reference"):
            await append_observation(
                session,
                BINDING.plugin_id,
                "delivery",
                Observation(payload_id=delivery.id),
                legacy=scoped,
            )


@pytest.mark.parametrize("adoption_database", [True], indirect=True)
async def test_new_records_and_observations_link_to_adopted_evidence(adoption_database, capacity):
    _, _, sessions = adoption_database
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, BINDING, ADAPTER)
    await assert_linked_writes(sessions, capacity(), legacy)


async def assert_linked_writes(sessions, admission, legacy):
    archive = PluginArchive(
        sessions,
        BINDING,
        admission,
        legacy=legacy,
        context=ArchiveContext(
            transaction_session=transaction_session, import_id=legacy_id(IMPORT, 1)
        ),
    )
    payload = await archive.append_payload(
        LEGACY_BODY, media_type="application/json", channel="delivery"
    )
    # Exercise one INSERT containing distinct shapes and offsets.
    ordinary = raw_record("fresh-generic", {"value": 8})
    ordinary["channel"] = "delivery"
    linked: RawRecord = {**ordinary, "key": "fresh-linked", "payload_id": payload.id}
    ordinary_saved, saved = await archive.append_records([ordinary, linked])
    native_payload = await archive.append_payload(
        b"native", media_type="application/json", channel="delivery"
    )
    native_link = {**ordinary, "key": "mixed", "payload_id": native_payload.id}
    (mixed_saved,) = await archive.append_records([native_link])
    async with sessions.begin() as session:
        observation = Observation(
            record_id=legacy_id(RECORD, 1),
            payload_id=payload.id,
            import_id=legacy_id(IMPORT, 1),
            key="adopted",
        )
        delivery = await append_observation(
            session, BINDING.plugin_id, "delivery", observation, legacy=legacy
        )
        assert (
            await append_observation(
                session, BINDING.plugin_id, "delivery", observation, legacy=legacy
            )
            == delivery
        )
        with pytest.raises(PluginArchiveError, match="archive_observation_conflict"):
            await append_observation(
                session, BINDING.plugin_id, "delivery", Observation(key="adopted")
            )
        record = (
            (
                await session.execute(
                    select(PluginRecord.__table__).where(PluginRecord.id == saved.id)
                )
            )
            .mappings()
            .one()
        )
        event = (
            (
                await session.execute(
                    select(PluginObservation.__table__).where(PluginObservation.id == delivery)
                )
            )
            .mappings()
            .one()
        )
        mappings = dict(
            (
                await session.execute(
                    select(PluginLegacyArchive.canonical_record_id, PluginLegacyArchive.id)
                )
            ).all()
        )
        assert record["legacy_payload_id"] == mappings[payload.id]
        assert record["legacy_import_id"] == mappings[legacy_id(IMPORT, 1)]
        assert event["legacy_payload_id"] == mappings[payload.id]
        assert event["legacy_import_id"] == mappings[legacy_id(IMPORT, 1)]
        assert event["legacy_record_id"] == mappings[legacy_id(RECORD, 1)]
        assert record["payload_id"] is None and record["import_id"] is None
        assert (
            event["payload_id"] is None
            and event["import_id"] is None
            and event["record_id"] is None
        )
        mixed = await session.get(PluginRecord, mixed_saved.id)
        assert mixed.payload_id == native_payload.id and mixed.legacy_payload_id is None
        assert mixed.import_id is None and mixed.legacy_import_id == mappings[legacy_id(IMPORT, 1)]
        no_payload = await session.get(PluginRecord, ordinary_saved.id)
        assert no_payload.payload_id is None and no_payload.legacy_payload_id is None
        assert await session.scalar(select(func.count()).select_from(PluginPayload)) == 1
    replay = await read_replay(archive, sessions)
    assert next(row for row in replay if row["record_id"] == saved.id)["payload_id"] == payload.id


async def test_latest_replay_uses_existing_transaction_and_rolls_back(adoption_database, capacity):
    historical, _, sessions = adoption_database
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, BINDING, ADAPTER if historical else None)
    archive = PluginArchive(
        sessions,
        BINDING,
        capacity(),
        legacy=legacy,
        context=ArchiveContext(transaction_session=transaction_session),
    )
    sink = []

    async def project(session, binding, output):
        assert session.in_transaction() and binding == BINDING
        await session.execute(
            text("UPDATE installed_plugins SET generation=generation+1 WHERE id=:id"),
            {"id": binding.plugin_id},
        )
        sink.append(output.record_id)

    archive.projection_writer = project
    body = {"value": 8}
    record = raw_record("same", body)
    record["channel"] = "delivery"
    (latest,) = await archive.append_records([record])
    with pytest.raises(RuntimeError, match="synthetic_replay_error"):
        async with sessions.begin() as session:
            transaction = SessionTransaction(session)
            async for page in archive.replay(
                "quantity", since="2026-01-01", transaction=transaction, page_size=1
            ):
                async with archive.batch(transaction=transaction) as batch:
                    for row in page:
                        await batch.project(
                            "steps",
                            {"start_time": datetime(2026, 1, 1, tzinfo=UTC)},
                            record_id=row["record_id"],
                            key=row["key"],
                        )
            raise RuntimeError("synthetic_replay_error")
    assert len(sink) == 1 + int(historical)
    assert latest.id in sink
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, BINDING.plugin_id)
        assert plugin is not None and plugin.generation == 0


@pytest.mark.parametrize("adoption_database", [True], indirect=True)
async def test_adoption_recomputes_legacy_record_digest(adoption_database):
    _, engine, sessions = adoption_database
    with engine.begin() as connection:
        insert_old_record(
            connection, key="damaged", row_id=3, body=None, linked=False, digest=LEGACY_VERSION
        )
    with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
        async with sessions.begin() as session:
            await adopt_legacy_archive(session, BINDING, ADAPTER)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginLegacyArchive)) == 0


@pytest.mark.parametrize("adoption_database", [True], indirect=True)
@pytest.mark.parametrize(
    "received_at", ["2026-01-01", "2025-12-31"], ids=["same-time", "clock-skew"]
)
async def test_replay_uses_numeric_legacy_id_for_version_order(
    adoption_database, capacity, received_at
):
    _, engine, sessions = adoption_database
    with engine.begin() as connection:
        insert_old_record(
            connection,
            key="same",
            row_id=10,
            body=None,
            linked=False,
            received_at=datetime.fromisoformat(received_at).replace(tzinfo=UTC),
        )
    async with sessions.begin() as session:
        legacy = await adopt_legacy_archive(session, BINDING, ADAPTER)
    archive = PluginArchive(
        sessions,
        BINDING,
        capacity(),
        legacy=legacy,
        context=ArchiveContext(transaction_session=transaction_session),
    )
    replay = await read_replay(archive, sessions)
    [version] = [row for row in replay if row["key"] == "same"]
    assert version["record_id"] == legacy_id(RECORD, 10)
    assert version["body"] is None


async def test_replay_page_budget_charges_device_and_envelope(
    archive_sessions, capacity, monkeypatch
):
    import app.services.archive.plugin_records as records

    archive = PluginArchive(
        archive_sessions,
        BINDING,
        capacity(),
        context=ArchiveContext(transaction_session=transaction_session),
    )
    await seed_plugins(archive_sessions, BINDING.plugin_id)
    batch = [raw_record(key, None) for key in ("a", "b")]
    for record in batch:
        record["device"] = {"name": "x" * 650 + "é" * 50}
    await archive.append_records(batch)
    monkeypatch.setattr(records, "BATCH_BYTES", 1300)
    async with archive_sessions.begin() as session:
        pages = [
            page
            async for page in archive.replay(
                "quantity",
                since="2026-01-01",
                transaction=SessionTransaction(session),
                page_size=20,
            )
        ]
    assert [len(page) for page in pages] == [1, 1]
    assert all(len(records.canonical_json(page).encode("utf-8")) <= 1300 for page in pages)
