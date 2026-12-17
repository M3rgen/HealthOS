"""Synthetic archive fixtures for the live verify command."""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from cli_records import cli_database as cli_database
from sqlalchemy import JSON, Text, cast, insert, literal, select
from sqlalchemy.dialects.postgresql import JSONB
from support import pg_backend
from typer.testing import CliRunner

from app.apple.records import body_digest
from app.cli import main as cli
from app.core.normalization import payload_hash
from app.garmin.exchange import GarminExchange
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.models.apple_packages import AppleImportPackage
from app.models.garmin import GarminApiResponse, GarminRawRecord
from app.models.garmin_files import GarminActivityFile
from app.models.plugin_archive import (
    PluginLegacyArchive,
    PluginPayload,
    PluginPayloadChunk,
    PluginRecord,
)
from app.models.plugins import InstalledPlugin
from app.models.raw_versions import RawApiResponse
from app.models.state import SyncState
from app.services.archive import archive_verification, provider_verification
from app.services.archive.plugin_adoption import content_hash
from app.services.identities import identity_verification

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
BODY = b"synthetic-original"
CHANGED = b"synthetic-originaL"
RECORD = {"units": [1.25, 0], "label": "örnek"}
PRIVATE = "synthetic-private-marker"
OWNER = "synthetic-plugin"


def _exchange(kind="daily", body=BODY, **options):
    return GarminExchange(
        STAMP, kind, PRIVATE, "GET", "/synthetic", None, 0, 200, {}, body, **options
    )


def _inline(row_id="inline", body=BODY):
    return PluginPayload(
        id=row_id,
        plugin_id=OWNER,
        channel=PRIVATE,
        source=row_id,
        media_type="bytes",
        headers={},
        body=body,
        body_sha256=sha256(BODY).hexdigest(),
        body_size=len(BODY),
        complete=True,
    )


async def _owner(session):
    await session.execute(insert(InstalledPlugin), {"id": OWNER, "registry_identity": "fixture"})


async def _scan(sessions):
    async with sessions() as session:
        return await provider_verification.verify_providers(session)


def _counts(checks):
    return checks.checked, checks.unavailable, checks.mismatches


@pytest.mark.parametrize(
    ("family", "target", "code", "checked"),
    [
        ("Garmin", "exchange", "body-digest", 3),
        ("Garmin", "raw", "record-digest", 3),
        ("Garmin", "fit", "body-digest", 3),
        ("Apple", "receiver", "body-digest", 2),
        ("Apple", "raw", "record-digest", 2),
        ("Plugin/Eklenti", "inline", "body-digest", 2),
        ("Plugin/Eklenti", "record", "record-digest", 2),
    ],
)
async def test_each_family_detects_one_bad_byte(sessions, family, target, code, checked):
    wrong = RECORD | {"units": [1.25, 1]}
    async with sessions.begin() as session:
        await _owner(session)
        exchange = _exchange().row()
        if (family, target) == ("Garmin", "exchange"):
            exchange["body"] = CHANGED
        response = await session.scalar(
            insert(GarminApiResponse).returning(GarminApiResponse.id), exchange
        )
        raw = await session.scalar(
            insert(GarminRawRecord).returning(GarminRawRecord.id),
            dict(
                kind="daily",
                key=PRIVATE,
                first_seen_at=STAMP,
                response_id=response,
                body=wrong if (family, target) == ("Garmin", "raw") else RECORD,
                body_sha256=payload_hash(RECORD),
            ),
        )
        session.add_all(
            [
                GarminActivityFile(
                    id=1,
                    activity_id=PRIVATE,
                    activity_sha256=sha256(b"activity").hexdigest(),
                    raw_record_id=raw,
                    fetched_at=STAMP,
                    body=CHANGED if target == "fit" else BODY,
                    sha256=sha256(BODY).hexdigest(),
                    size=len(BODY),
                ),
                ApplePayload(
                    received_at=STAMP,
                    channel="hae",
                    headers={},
                    body=CHANGED if target == "receiver" else BODY,
                    body_sha256=sha256(BODY).hexdigest(),
                    body_size=len(BODY),
                ),
                AppleRawRecord(
                    channel="hae",
                    kind="hae-metric",
                    type="synthetic",
                    key=PRIVATE,
                    first_seen_at=STAMP,
                    body=wrong if (family, target) == ("Apple", "raw") else RECORD,
                    body_sha256=body_digest(RECORD),
                ),
                _inline(body=CHANGED if target == "inline" else BODY),
                PluginRecord(
                    id="fixture-record",
                    plugin_id=OWNER,
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=PRIVATE,
                    body=wrong if target == "record" else RECORD,
                    content_hash=content_hash(RECORD),
                ),
            ]
        )
    results = await _scan(sessions)
    assert _counts(results[family]) == (checked, 0, 1)
    assert len(results[family].diagnostics) == 1
    assert results[family].diagnostics[0].startswith(f"{family} {code} #")
    assert PRIVATE not in results[family].diagnostics[0]
    assert sum(result.mismatches for result in results.values()) == 1


@pytest.mark.parametrize(
    ("original", "stored", "status"),
    [
        pytest.param(-0.0, 0.0, "unreproducible", id="negative-zero"),
        pytest.param(1e16, 10**16, "unreproducible", id="large-float"),
        pytest.param(-1e16, -(10**16), "unreproducible", id="negative-large-float"),
        pytest.param(1.5e300, 15 * 10**299, "unreproducible", id="huge-float"),
        pytest.param(
            1.7976931348623157e308, 17976931348623157 * 10**292, "unreproducible", id="max-float"
        ),
        pytest.param(10**16, 10**16, "verified", id="matching-large-integer"),
        pytest.param(0.0, 0.0, "verified", id="matching-zero"),
        pytest.param(10**16 - 2, 10**16 - 1, "mismatch", id="changed-digit"),
        pytest.param({"before": 0}, {"after": 0}, "mismatch", id="changed-key"),
        pytest.param("1.0", "0.0", "mismatch", id="changed-string"),
    ],
)
def test_verify_provider_record_after_storage(cli_database, original, stored, status):
    before, after = ({"nested": [value]} for value in (original, stored))

    async def seed():
        async with cli_database.begin() as session:
            session.add_all(
                [
                    GarminRawRecord(
                        kind="synthetic",
                        key=PRIVATE,
                        body=after,
                        first_seen_at=STAMP,
                        body_sha256=payload_hash(before),
                    ),
                    AppleRawRecord(
                        channel="hae",
                        kind="hae-metric",
                        type="synthetic",
                        key=PRIVATE,
                        body=after,
                        first_seen_at=STAMP,
                        body_sha256=body_digest(before),
                    ),
                ]
            )

    asyncio.run(seed())
    result = CliRunner().invoke(cli.app, ["verify"])
    mismatch = int(status == "mismatch")
    unreproducible = status == "unreproducible"
    checked = int(not unreproducible)
    assert result.exit_code == mismatch, result.output
    assert result.stderr.splitlines() == (
        ["Garmin record-digest #1", "Apple record-digest #1"] if mismatch else []
    )
    expected_suffix = ", cannot be reproduced / yeniden üretilemez 1" if unreproducible else ""
    expected = [
        "Verified 0 raw records, 0 earlier versions, "
        "0 stored Google responses and 0 identity aliases",
        *[
            f"{family}: checked / denetlenen {checked}, unavailable / erişilemeyen 0, "
            f"mismatches / uyuşmazlık {mismatch}{expected_suffix}"
            for family in ("Garmin", "Apple")
        ],
        "Plugin/Eklenti: checked / denetlenen 0, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0",
    ]
    if unreproducible:
        expected.append(
            "The database may have stored some numbers in its own form (-0.0 as 0.0, 1e+16 as "
            "10000000000000000), so these digests cannot be reproduced; a changed record holding "
            "such numbers may be counted here too. / Veritabanı bazı sayıları kendi biçiminde "
            "saklamış olabilir (-0.0'ı 0.0, 1e+16'yı 10000000000000000 olarak); bu yüzden bu kayıt "
            "özetleri yeniden üretilemez; böyle sayılar taşıyan değişmiş bir kayıt da burada "
            "sayılabilir."
        )
    assert result.stdout == "\n".join(expected) + "\n"


async def test_plugin_record_preserves_negative_zero(sessions):
    body = {"nested": [-0.0]}
    async with sessions.begin() as session:
        await _owner(session)
        session.add(
            PluginRecord(
                id="negative-zero",
                plugin_id=OWNER,
                channel=PRIVATE,
                kind="synthetic",
                source_key=PRIVATE,
                body=body,
                content_hash=content_hash(body),
            )
        )
    plugin = (await _scan(sessions))["Plugin/Eklenti"]
    assert _counts(plugin) == (1, 0, 0)
    assert plugin.unreproducible == 0


async def test_placeholder_metadata_and_discarded_upload_are_reported_unavailable(sessions):
    async with sessions.begin() as session:
        upload = AppleImport(
            channel="export", origin="upload", status="completed", started_at=STAMP
        )
        await session.execute(
            insert(GarminApiResponse),
            [
                _exchange("token").row(),
                _exchange("daily", secrets=("original",)).row(),
                _exchange("activity-files", metadata_only=True).row(),
                _exchange("activity-files").row(),
                _exchange("daily", b"", complete=False).row(),
            ],
        )
        session.add_all(
            [
                upload,
                AppleImport(channel="export", origin="cli", status="completed", started_at=STAMP),
                AppleImport(channel="hae", origin="receiver", status="completed", started_at=STAMP),
            ]
        )
        await session.flush()
        session.add(
            AppleImportPackage(
                id=1,
                import_id=upload.id,
                sha256=sha256(BODY).hexdigest(),
                byte_size=len(BODY),
                format="xml",
                member_list="none",
                members_listed=0,
                skipped_members={},
                skipped_elements={},
            )
        )
    results = await _scan(sessions)
    assert _counts(results["Garmin"]) == (2, 3, 0)
    assert _counts(results["Apple"]) == (0, 2, 0)


def _chunk(stream_id, ordinal, body):
    return PluginPayloadChunk(
        stream_id=stream_id,
        ordinal=ordinal,
        plugin_id=OWNER,
        channel=PRIVATE,
        body=body,
        sha256=sha256(body).hexdigest(),
        size_bytes=len(body),
    )


def _receipt(stream_id, body, *, complete=True):
    row = _inline(stream_id, None)
    row.stream_id = stream_id
    row.body_sha256 = sha256(body).hexdigest()
    row.body_size = len(body)
    row.complete = complete
    row.error_code = None if complete else "archive_stream_incomplete"
    return row


async def test_inline_chunk_order_and_partial_receipt(sessions):
    async with sessions.begin() as session:
        await _owner(session)
        bad_chunk = _chunk("bad-chunk", 0, b"different")
        bad_chunk.sha256 = sha256(b"original").hexdigest()
        session.add_all(
            [
                _chunk("ordered", 1, b"end"),
                _chunk("ordered", 0, b"start"),
                _chunk("partial", 0, b"fragment"),
                _chunk("detached", 0, b"committed"),
                _chunk("wrong-order", 0, b"end"),
                _chunk("wrong-order", 1, b"start"),
                _chunk("gap", 1, b"end"),
                bad_chunk,
            ]
        )
    async with sessions.begin() as session:
        session.add_all(
            [
                _inline(),
                _inline("missing-inline", None),
                _receipt("ordered", b"startend"),
                _receipt("partial", b"fragment", complete=False),
                _receipt("wrong-order", b"startend"),
                _receipt("gap", b"end"),
                _receipt("bad-chunk", b"different"),
                _receipt("empty", b""),
                _receipt("missing-chunks", b"missing"),
                PluginRecord(
                    id="json-null",
                    plugin_id=OWNER,
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=PRIVATE,
                    body=None,
                    content_hash=content_hash(None),
                ),
            ]
        )
    plugin = (await _scan(sessions))["Plugin/Eklenti"]
    assert _counts(plugin) == (18, 2, 5)
    assert [line.split()[1] for line in plugin.diagnostics] == [
        "body-missing",
        "chunk-digest",
        "chunk-ordinal",
        "stream-digest",
        "stream-digest",
    ]


async def test_adopted_evidence_checks_the_resolved_body_and_never_uses_arbitrary_tables(sessions):
    digest = payload_hash(RECORD)
    async with sessions.begin() as session:
        await _owner(session)
        ids = [
            await session.scalar(
                insert(GarminRawRecord).returning(GarminRawRecord.id),
                dict(
                    kind="synthetic",
                    key=f"key-{idx}",
                    body=body,
                    first_seen_at=STAMP,
                    body_sha256=digest,
                ),
            )
            for idx, body in enumerate([RECORD, RECORD | {"label": "other"}])
        ]
        for idx, (name, pk) in enumerate(
            [
                ("garmin_raw_records", str(ids[0])),
                ("garmin_raw_records", str(ids[1])),
                ("garmin_raw_records", "555"),
                ("private-unknown-fixture", "1"),
            ]
        ):
            session.add(
                PluginLegacyArchive(
                    id=f"mapping-{idx}",
                    plugin_id=OWNER,
                    evidence_type="record",
                    legacy_table=name,
                    legacy_pk=pk,
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=f"record-{idx}",
                    content_hash=digest,
                    canonical_record_id=f"legacy:{idx}",
                    verified_count=4,
                    verified_sha256=digest,
                )
            )
    plugin = (await _scan(sessions))["Plugin/Eklenti"]
    assert _counts(plugin) == (3, 1, 2)
    assert plugin.diagnostics == [
        "Plugin/Eklenti legacy-evidence #2",
        "Plugin/Eklenti legacy-evidence #3",
    ]


WRITTEN_UNITS = {"units": [1.0000000000000002, 0]}
# The same double from another decimal: only the stored text tells them apart.
CHANGED_TEXT = '{"units": [1.0000000000000003, 0]}'
REPEATED_TEXT = '{"units": [1.0000000000000002, 0], "units": [1.0000000000000002, 0]}'
# PostgreSQL stores Garmin and Apple bodies as jsonb, plugin bodies as json (kept text).
ON_POSTGRES = pg_backend.BACKEND == "postgres"


def _as_stored(text: str, *, jsonb: bool):
    """The text as the engine takes it: PostgreSQL gets decimal text cast to the column type."""
    if ON_POSTGRES:
        return cast(literal(text, Text), JSONB() if jsonb else JSON())
    return literal(text, Text)


async def test_records_and_adopted_evidence_are_judged_from_their_stored_text(sessions):
    async with sessions.begin() as session:
        await _owner(session)
        garmin_ids = []
        for idx, stored in enumerate((CHANGED_TEXT, REPEATED_TEXT)):
            garmin_ids.append(
                await session.scalar(
                    insert(GarminRawRecord)
                    .values(
                        kind="synthetic",
                        key=f"key-{idx}",
                        body=_as_stored(stored, jsonb=True),
                        first_seen_at=STAMP,
                        body_sha256=payload_hash(WRITTEN_UNITS),
                    )
                    .returning(GarminRawRecord.id)
                )
            )
            await session.execute(
                insert(AppleRawRecord).values(
                    channel="hae",
                    kind="hae-metric",
                    type="synthetic",
                    key=f"key-{idx}",
                    body=_as_stored(stored, jsonb=True),
                    first_seen_at=STAMP,
                    body_sha256=body_digest(WRITTEN_UNITS),
                )
            )
            await session.execute(
                insert(PluginRecord).values(
                    id=f"text-{idx}",
                    plugin_id=OWNER,
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=f"text-{idx}",
                    body=_as_stored(stored, jsonb=False),
                    content_hash=content_hash(WRITTEN_UNITS),
                )
            )
        for idx, pk in enumerate(garmin_ids):
            session.add(
                PluginLegacyArchive(
                    id=f"text-mapping-{idx}",
                    plugin_id=OWNER,
                    evidence_type="record",
                    legacy_table="garmin_raw_records",
                    legacy_pk=str(pk),
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=f"text-record-{idx}",
                    content_hash=payload_hash(WRITTEN_UNITS),
                    canonical_record_id=f"legacy:text-{idx}",
                    verified_count=4,
                    verified_sha256=payload_hash(WRITTEN_UNITS),
                )
            )
    results = await _scan(sessions)
    # A decoded body hashes as the writer's; the text is no body a writer produced. The zero
    # it holds does not make it "cannot be reproduced". jsonb keeps the changed decimal digit
    # for digit, but cannot hold a repeated member: it stores the last one, which is the
    # writer's body, so on PostgreSQL that Garmin and Apple row (and the evidence over it) is
    # the writer's text and verifies. Plugin bodies are json there and keep the repetition.
    if ON_POSTGRES:
        async with sessions() as session:
            kept = await session.scalar(
                select(cast(GarminRawRecord.body, Text)).where(GarminRawRecord.key == "key-1")
            )
        assert kept == '{"units": [1.0000000000000002, 0]}'
    for family in ("Garmin", "Apple"):
        changed = 1 if ON_POSTGRES else 2
        assert _counts(results[family]) == (2, 0, changed)
        assert results[family].unreproducible == 0
        assert results[family].diagnostics == [
            f"{family} record-digest #{index}" for index in range(1, changed + 1)
        ]
    plugin = results["Plugin/Eklenti"]
    evidence = ["Plugin/Eklenti legacy-evidence #3"]
    if not ON_POSTGRES:
        evidence.append("Plugin/Eklenti legacy-evidence #4")
    assert _counts(plugin) == (4, 0, 2 + len(evidence))
    assert plugin.diagnostics == [
        "Plugin/Eklenti record-digest #1",
        "Plugin/Eklenti record-digest #2",
        *evidence,
    ]


# The review's case: an unpaired surrogate beside a float zero, which made Garmin and Apple
# count the record as not reproducible (exit 0) while UTF-8 hashing failed.
NOT_WRITTEN_TEXT = {
    "unpaired-surrogate": '{"nested": ["\\ud800", 0.0]}',
    "nul": '{"nested": ["\\u0000", 0.0]}',
    "repeated-member": '{"nested": [1, 0.0], "nested": [1, 0.0]}',
    "leading-zero": '{"nested": [01, 0.0]}',
    "trailing-content": '{"nested": [1, 0.0]} true',
}


@pytest.mark.parametrize("label", sorted(NOT_WRITTEN_TEXT))
def test_verify_refuses_provider_text_no_writer_stored(cli_database, label):
    written = {"nested": [1, 0.0]}
    stored = literal(NOT_WRITTEN_TEXT[label], Text)

    async def seed():
        async with cli_database.begin() as session:
            await _owner(session)
            await session.execute(
                insert(GarminRawRecord).values(
                    kind="synthetic",
                    key=PRIVATE,
                    body=stored,
                    first_seen_at=STAMP,
                    body_sha256=payload_hash(written),
                )
            )
            await session.execute(
                insert(AppleRawRecord).values(
                    channel="hae",
                    kind="hae-metric",
                    type="synthetic",
                    key=PRIVATE,
                    body=stored,
                    first_seen_at=STAMP,
                    body_sha256=body_digest(written),
                )
            )
            await session.execute(
                insert(PluginRecord).values(
                    id="text-record",
                    plugin_id=OWNER,
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=PRIVATE,
                    body=stored,
                    content_hash=content_hash(written),
                )
            )

    asyncio.run(seed())
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    for family in ("Garmin", "Apple", "Plugin/Eklenti"):
        assert (
            f"{family}: checked / denetlenen 1, unavailable / erişilemeyen 0, "
            "mismatches / uyuşmazlık 1"
        ) in result.stdout.splitlines()
        assert f"{family} record-digest #1" in result.stderr
    assert "cannot be reproduced" not in result.stdout
    assert "Error" not in result.output and "Traceback" not in result.output
    assert PRIVATE not in result.output


@pytest.mark.parametrize(
    "respells",
    [
        pytest.param(
            False,
            id="text-kept",
            marks=pytest.mark.skipif(
                ON_POSTGRES,
                reason="PostgreSQL jsonb always respells -0.0; only the SQLite test engine keeps "
                "the written text (jsonb-respells asserts PostgreSQL's behaviour)",
            ),
        ),
        pytest.param(True, id="jsonb-respells"),
    ],
)
async def test_adopted_evidence_takes_the_bounded_writer_spellings(sessions, monkeypatch, respells):
    from app.db.dialect import DATABASES

    monkeypatch.setattr(type(DATABASES["sqlite"]), "raw_json_respells_numbers", respells)
    written = {"x": -0.0, "y": 1}
    cases = {
        "respelled": {"x": 0.0, "y": 1},
        # A value changed beside the zero: no writer spelling reproduces the digest.
        "changed": {"x": 0.0, "y": 2},
    }
    async with sessions.begin() as session:
        await _owner(session)
        for idx, (label, stored) in enumerate(sorted(cases.items())):
            record_id = await session.scalar(
                insert(GarminRawRecord)
                .values(
                    kind="synthetic",
                    key=f"evidence-{label}",
                    body=stored,
                    first_seen_at=STAMP,
                    body_sha256=payload_hash(written),
                )
                .returning(GarminRawRecord.id)
            )
            session.add(
                PluginLegacyArchive(
                    id=f"evidence-{idx}",
                    plugin_id=OWNER,
                    evidence_type="record",
                    legacy_table="garmin_raw_records",
                    legacy_pk=str(record_id),
                    channel=PRIVATE,
                    kind="synthetic",
                    source_key=f"evidence-{label}",
                    content_hash=payload_hash(written),
                    canonical_record_id=f"legacy:evidence-{idx}",
                    verified_count=1,
                    verified_sha256=payload_hash(written),
                )
            )
    plugin = (await _scan(sessions))["Plugin/Eklenti"]
    if respells:
        assert (_counts(plugin), plugin.respelled) == ((1, 0, 1), 1)
    else:
        assert (_counts(plugin), plugin.respelled) == ((2, 0, 2), 0)
    assert plugin.unreproducible == 0


def test_google_identity_and_sync_refusals_remain(cli_database, monkeypatch):
    async def seed():
        async with cli_database.begin() as session:
            await _owner(session)
            session.add_all(
                [
                    RawApiResponse(
                        fetched_at=STAMP,
                        source="synthetic",
                        context_id="synthetic",
                        data_type="steps",
                        method="GET",
                        path="/synthetic",
                        attempt=0,
                        status_code=200,
                        headers={},
                        body=CHANGED,
                        body_sha256=sha256(BODY).hexdigest(),
                        body_size=len(BODY),
                        complete=True,
                    ),
                    SyncState(data_type="steps", last_error="synthetic sync failure"),
                    *[_inline(f"payload-{idx}", CHANGED) for idx in range(12)],
                ]
            )

    asyncio.run(seed())

    async def identities(_session):
        return 2, ["synthetic identity refusal"], ["synthetic identity note"]

    monkeypatch.setattr(identity_verification, "verify_identities", identities)

    async def legacy_tuple():
        async with cli_database() as session:
            return await archive_verification.verify_archive(session)

    count, versions, responses, aliases, errors, notes, failed = asyncio.run(legacy_tuple())
    assert (count, versions, responses, aliases) == (0, 0, 1, 2)
    assert notes == ["synthetic identity note"]
    assert failed == [{"data_type": "steps", "last_error": "synthetic sync failure"}]
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stdout.splitlines() == [
        "Verified 0 raw records, 0 earlier versions, "
        "1 stored Google responses and 2 identity aliases",
        "Garmin: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0",
        "Apple: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0",
        "Plugin/Eklenti: checked / denetlenen 12, "
        "unavailable / erişilemeyen 0, mismatches / uyuşmazlık 12",
    ]
    assert errors[0] == "stored Google response 1 no longer matches its SHA-256"
    assert errors[1] == "synthetic identity refusal"
    assert result.stderr.splitlines() == [
        "note: synthetic identity note",
        *errors,
        "sync error: steps: synthetic sync failure",
    ]
    assert errors[2:] == [f"Plugin/Eklenti body-digest #{idx}" for idx in range(1, 11)]
    assert all(value not in result.output for value in (PRIVATE, OWNER, "payload-"))


def test_provider_records_tell_historical_text_and_reader_limits_apart(cli_database):
    import json

    written = {"nested": [1, 0.0], "note": "synthetic\u0000value"}
    deep = "[" * 9_983 + "1.5" + "]" * 9_983
    texts = {
        # A pre-jsonb SQLite writer's text: U+0000, digest intact.
        "historical": (json.dumps(written), written),
        # The same text against another body's digest: proven corruption.
        "corrupt": (json.dumps(written), {"nested": [2, 0.0]}),
        "deep": ('{"nested": ' + deep + "}", {"nested": [1]}),
    }

    async def seed():
        async with cli_database.begin() as session:
            await _owner(session)
            for label, (stored, digest_of) in texts.items():
                body = literal(stored, Text)
                await session.execute(
                    insert(GarminRawRecord).values(
                        kind="synthetic",
                        key=f"text-{label}",
                        body=body,
                        first_seen_at=STAMP,
                        body_sha256=payload_hash(digest_of),
                    )
                )
                await session.execute(
                    insert(PluginRecord).values(
                        id=f"text-{label}",
                        plugin_id=OWNER,
                        channel=PRIVATE,
                        kind="synthetic",
                        source_key=f"text-{label}",
                        body=body,
                        content_hash=content_hash(digest_of),
                    )
                )

    asyncio.run(seed())
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    for family in ("Garmin", "Plugin/Eklenti"):
        assert (
            f"{family}: checked / denetlenen 3, unavailable / erişilemeyen 0, "
            "mismatches / uyuşmazlık 1, unsupported historical text / desteklenmeyen eski metin 1, "
            "reader limit / okuyucu sınırı 1"
        ) in result.stdout.splitlines()
        for code in ("record-digest", "historical-text", "reader-limit"):
            assert any(line.startswith(f"{family} {code} #") for line in result.stderr.splitlines())
    assert "synthetic\\u0000value" not in result.output and "synthetic\x00" not in result.output
