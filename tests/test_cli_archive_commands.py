"""Archive CLI streams, schema gates and source-engine cleanup keep their contracts."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cli_records import cli_database as cli_database
from typer.testing import CliRunner

import app.services.archive.raw_history_import as raw_history_import
import app.services.archive.raw_history_source as raw_history_source
import app.services.archive.raw_history_types as raw_history_types
import app.services.archive.raw_history_verification as raw_history_verification
import app.services.identities.identity_schema as identity_schema
import app.services.identities.identity_verification as identity_verification
from app.cli import main as cli
from app.models.raw_versions import RawApiResponse
from app.services.archive import manual_flags, raw_history

RUNNER = CliRunner()


@pytest.mark.parametrize("destination", ["stdout", "file"])
@pytest.mark.parametrize("valid", [False, True])
def test_export_preserves_binary_bytes_and_stderr_metadata(
    cli_database, tmp_path, destination, valid
):
    body = b"\x00\xff\x80\r\n" + "ölçüm".encode()

    async def seed():
        async with cli_database.begin() as session:
            session.add(
                RawApiResponse(
                    fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
                    source="probe",
                    context_id="test",
                    data_type="steps",
                    method="GET",
                    path="/test",
                    attempt=0,
                    status_code=200,
                    headers={"content-encoding": "gzip"},
                    body=body,
                    body_sha256=hashlib.sha256(body).hexdigest() if valid else "0" * 64,
                    body_size=len(body),
                    complete=True,
                )
            )

    asyncio.run(seed())
    target = tmp_path / "response.bin"
    args = ["export-response", "1"]
    if destination == "file":
        target.write_bytes(b"existing output")
        args.extend(["-o", str(target)])
    result = RUNNER.invoke(cli.app, args)
    assert result.exit_code == (0 if valid else 1)
    assert result.stdout_bytes == (body if valid and destination == "stdout" else b"")
    metadata, *errors = result.stderr.splitlines()
    assert json.loads(metadata)["body_size"] == len(body)
    assert json.loads(metadata)["content_encoding"] == "gzip"
    assert errors == ([] if valid else ["the stored body no longer matches its SHA-256"])
    if destination == "file":
        assert target.read_bytes() == (body if valid else b"existing output")
    # Metadata filters use UTC and preserve JSON without leaking the binary body.
    listed = RUNNER.invoke(
        cli.app,
        [
            "responses",
            "--data-type",
            "steps",
            "--context",
            "test",
            "--since",
            "2026-01-01",
        ],
    )
    assert listed.exit_code == 0 and listed.stderr == ""
    assert json.loads(listed.stdout) == [json.loads(metadata)]


def test_missing_records_keep_empty_stdout_and_error_codes(cli_database):
    exported = RUNNER.invoke(cli.app, ["export-response", "42"])
    assert exported.exit_code == 1
    assert exported.stdout_bytes == b""
    assert exported.stderr == "no stored response 42\n"
    history = RUNNER.invoke(cli.app, ["history", "--data-type", "steps", "--id", "missing"])
    assert history.exit_code == 1
    assert history.stdout == "[]\n"
    assert history.stderr == "no record steps/missing\n"


def test_history_forwards_read_only_filters_and_keeps_unicode(cli_database, monkeypatch):
    report = [{"label": "ölçüm"}]
    read = AsyncMock(return_value=report)
    monkeypatch.setattr(raw_history, "record_history", read)
    result = RUNNER.invoke(
        cli.app,
        [
            "history",
            "--data-type",
            "steps",
            "--id",
            "sample",
            "--since",
            "2026-01-02T03:04:05",
            "--limit",
            "1",
            "--no-payload",
        ],
    )
    assert result.exit_code == 0 and result.stderr == ""
    assert result.stdout == json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    assert read.await_args.args[1] == "steps"
    assert read.await_args.kwargs == {
        "google_id": "sample",
        "since": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "limit": 1,
        "include_payload": False,
    }


@pytest.mark.parametrize("missing_identity", [False, True])
def test_verify_schema_gates_stop_before_guard_and_record_queries(
    cli_database, monkeypatch, missing_identity
):
    monkeypatch.setattr(
        identity_schema, "identity_tables_missing", AsyncMock(return_value=missing_identity)
    )
    identities = AsyncMock(return_value=(0, ["identity schema needs upgrade"], ["older archive"]))
    flags = AsyncMock(return_value=["flag schema needs upgrade"])
    guards = AsyncMock(side_effect=AssertionError("must stop before guards"))
    monkeypatch.setattr(identity_verification, "verify_identities", identities)
    monkeypatch.setattr(manual_flags, "flag_schema_errors", flags)
    monkeypatch.setattr(raw_history_verification, "verify_guards", guards)
    result = RUNNER.invoke(cli.app, ["verify"])
    assert result.exit_code == 1
    assert result.stdout.startswith("Verified 0 raw records, 0 earlier versions, ")
    assert result.stderr == (
        "note: older archive\nidentity schema needs upgrade\n"
        if missing_identity
        else "flag schema needs upgrade\n"
    )
    assert flags.await_count == int(not missing_identity)
    assert identities.await_count == int(missing_identity)
    guards.assert_not_awaited()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("failure", ["report", "exception", "sighting"])
def test_import_failure_reports_and_disposes_every_source(
    cli_database, monkeypatch, dry_run, failure
):
    import sqlalchemy.ext.asyncio as db

    sources = [SimpleNamespace(dispose=AsyncMock()), SimpleNamespace(dispose=AsyncMock())]
    create = Mock(side_effect=sources)
    monkeypatch.setattr(db, "create_async_engine", create)
    monkeypatch.setattr(
        raw_history_source, "source_database_url", lambda value, _: f"sqlite:///{value}"
    )
    newest = AsyncMock(side_effect=[None, datetime(2026, 1, 1, tzinfo=UTC)])
    operation = AsyncMock(
        return_value=raw_history_types.ImportStats(source_hash_mismatches=["steps/test"])
    )
    failure_error = ValueError("synthetic source failure")
    if failure == "exception":
        operation.side_effect = failure_error
    elif failure == "sighting":
        newest.side_effect = failure_error
    monkeypatch.setattr(raw_history_source, "newest_sighting", newest)
    monkeypatch.setattr(raw_history_import, "import_versions", operation)
    args = ["import-versions", "--from-db", "older", "--from-db", "newer", "--batch-size", "1"]
    if dry_run:
        args.append("--dry-run")
    result = RUNNER.invoke(cli.app, args)
    assert result.exit_code == 1
    for source in sources:
        source.dispose.assert_awaited_once_with()
    if failure == "report":
        report = json.loads(result.stdout)
        assert report["dry_run"] is dry_run
        assert [item["database"] for item in report["sources"]] == ["newer", "older"]
        assert result.stderr == (
            "some dump rows were not imported (listed above); keep those dump files\n"
        )
    else:
        assert result.stdout == ""
        assert result.stderr == "Komut tamamlanamadı. Hata türü: ValueError\n"
    if failure != "sighting":
        operation.assert_any_await(cli_database, sources[1], batch_size=1, dry_run=dry_run)
    else:
        operation.assert_not_awaited()


def readiness_lines(
    checked, accepted=(), unsendable=(), inactive=0, inactive_unsendable=(), other=0
):
    from app.cli.archive_commands import READINESS_EXIT_0, READINESS_EXIT_1

    return [
        f"Live Google record IDs checked / Denetlenen etkin Google kayıt kimliği: {checked}",
        *(
            f"accepted Google record IDs / kabul edilen Google kayıt kimliği: {name}: {number}"
            for name, number in accepted
        ),
        *(
            f"cannot be sent / gönderilemez: {kind}: {category}: {number}"
            for kind, category, number in unsendable
        ),
        "Inactive Google record IDs (deleted, quarantined or superseded; not read while "
        f"inactive) / Etkin olmayan Google kayıt kimliği (etkin değilken okunmaz): {inactive}",
        *(
            "  inactive, form not sendable if it becomes live again / etkin değil, yeniden "
            f"etkinleşirse biçimi gönderilemez: {kind}: {category}: {number}"
            for kind, category, number in inactive_unsendable
        ),
        "Raw rows of types never used as record IDs / Kayıt kimliği olarak hiç kullanılmayan "
        f"türlerin ham satırları: {other}",
        READINESS_EXIT_0,
        READINESS_EXIT_1,
    ]


RESTING = "daily-resting-heart-rate"


def test_umay_readiness_counts_refused_record_ids_by_form_class_only(cli_database):
    """P07/P08 follow-up: the owner's pre-upgrade check prints counts per form class, no value."""
    from derived_records import DAY, store, summary

    kind = "daily-resting-heart-rate"
    witness_shaped = "Raw.garmin.17." + "c" * 64
    bare_hex = "D" * 64
    records = [
        summary(kind, "a", DAY, beatsPerMinute=55),
        summary(kind, "b", DAY, beatsPerMinute=56) | {"name": witness_shaped},
        summary(kind, "c", DAY, beatsPerMinute=57) | {"name": bare_hex},
        summary(kind, "d", DAY, beatsPerMinute=58) | {"name": "e" * 50},
    ]
    asyncio.run(store(cli_database, kind, *records))
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert result.stdout.splitlines() == readiness_lines(
        4, [("google_name", 2)], [(RESTING, "bare_digest", 1), (RESTING, "healthos_shape", 1)]
    )
    for value in (witness_shaped, bare_hex, "e" * 50):
        assert not any(value[i : i + 8] in result.output for i in range(len(value) - 7))
    assert not any(str(length) in result.output for length in (50, 78))


def test_umay_readiness_passes_a_clean_archive(cli_database):
    from derived_records import DAY, store, summary

    kind = "daily-resting-heart-rate"
    asyncio.run(store(cli_database, kind, summary(kind, "a", DAY, beatsPerMinute=55)))
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == readiness_lines(1, [("google_name", 1)])


def test_umay_readiness_ignores_an_ordinary_fit_import(cli_database):
    """Round 3, B3 (the reviewer's probe): a FIT import's file id (``garmin-fit:file:<sha>``) never
    reaches a selection reply; it was counted as a refusal and the check exited 1."""
    import fit_factory

    from app.services.providers.fit_import import import_fit_bytes
    from app.services.umay.codex_health import read_health

    day = fit_factory.START.date()

    async def seed_and_read():
        async with cli_database.begin() as session:
            await import_fit_bytes(session, fit_factory.activity(serial=4242))
        window = {"start_date": str(day), "end_date": str(day), "timezone": "UTC"}
        return [
            await read_health(cli_database, {"action": action, **window})
            for action in ("daily", "sessions")
        ]

    for reply in asyncio.run(seed_and_read()):
        assert "error" not in reply
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == readiness_lines(0, other=4)


def test_umay_readiness_reports_inactive_rows_apart(cli_database):
    """A deleted or quarantined row is never sent while inactive: counted, not a refusal."""
    from derived_records import DAY, store, summary
    from sqlalchemy import update

    from app.models.state import RawHealthData

    kind = "daily-resting-heart-rate"
    names = ("f" * 64, "users/me/dataPoints/deleted")

    async def seed():
        records = [
            summary(kind, str(n), DAY, beatsPerMinute=55 + n) | {"name": name}
            for n, name in enumerate(names)
        ]
        await store(cli_database, kind, *records)
        async with cli_database.begin() as session:
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.google_data_point_id == names[0])
                .values(is_quarantined=True, quarantine_reason="synthetic")
            )
            await session.execute(
                update(RawHealthData)
                .where(RawHealthData.google_data_point_id == names[1])
                .values(source_deleted_at=datetime(2026, 9, 30, tzinfo=UTC))
            )

    asyncio.run(seed())
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == readiness_lines(
        0, inactive=2, inactive_unsendable=[(RESTING, "bare_digest", 1)]
    )
    assert names[0][:8] not in result.output


def test_umay_readiness_and_the_read_agree_on_an_out_of_bound_direct_id(cli_database):
    """Round 3, B3 (the reviewer's probe): a Google name ``raw.garmin.<2**63>.<hex>`` passed the
    check as direct (exit 0), then ``daily`` blamed the query. The bound is now shared: the
    check counts it and the read refuses with the form's own code."""
    from derived_records import DAY, store, summary

    from app.services.umay.chat_relay import run_health_tool

    kind = "daily-resting-heart-rate"
    name = f"raw.garmin.{2**63}." + "c" * 64
    record = summary(kind, "a", DAY, beatsPerMinute=55) | {"name": name}
    asyncio.run(store(cli_database, kind, record))
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert result.stdout.splitlines() == readiness_lines(
        1, unsendable=[(RESTING, "healthos_shape", 1)]
    )
    arguments = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    call = {"tool": "health_archive", "arguments": arguments}
    reply, ok = asyncio.run(run_health_tool(call, cli_database))
    assert not ok and reply["code"] == "evidence_form_unsupported"
    assert reply["form_category"] == "healthos_shape"
    assert "Sorgu geçersiz" not in json.dumps(reply) and str(2**63) not in json.dumps(reply)


# Round 6: the check makes one claim, about forms; it no longer predicts which reads emit a record
# (rounds 4 and 5 tried and each review found another reader condition). These rows were pinned
# as exit 0 when every reader skipped them. Under the new definition a live id the selection
# cannot send is counted and gives exit 1 even when no read includes the record: exit 1 only
# says that a read which WOULD include it is refused. The read itself still succeeds, which
# is what the second half of each test pins. A deliberate change of the promise (report, round 6).


def _hex_name(n: int) -> str:
    return hashlib.sha256(f"synthetic round 4 {n}".encode()).hexdigest()


def test_umay_readiness_counts_an_exercise_no_read_includes(cli_database):
    from derived_records import DAY, T0, store
    from interpretation_records import exercise

    from app.services.umay.codex_health import read_health

    name = _hex_name(1)
    record = exercise("zero") | {"name": name}
    [key] = [k for k, value in record.items() if isinstance(value, dict) and "interval" in value]
    moment = T0.isoformat()
    record[key] = record[key] | {"interval": {"startTime": moment, "endTime": moment}}
    window = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}

    async def seed_and_read():
        await store(cli_database, "exercise", record)
        return await read_health(cli_database, {"action": "sessions", **window})

    reply = asyncio.run(seed_and_read())
    assert "error" not in reply and reply["summaries"] == []
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert "cannot be sent / gönderilemez: exercise: bare_digest: 1" in result.stdout
    assert name[:8] not in result.output


def test_umay_readiness_counts_a_summary_without_its_measurement(cli_database):
    from derived_records import DAY, store, summary

    from app.services.umay.codex_health import read_health

    name = _hex_name(2)
    window = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}

    async def seed_and_read():
        await store(cli_database, RESTING, summary(RESTING, "no-value", DAY) | {"name": name})
        return [
            await read_health(cli_database, {"action": action, **window})
            for action in ("daily", "baseline")
        ]

    for reply in asyncio.run(seed_and_read()):
        assert "error" not in reply, reply
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert f"cannot be sent / gönderilemez: {RESTING}: bare_digest: 1" in result.stdout


def test_umay_readiness_counts_an_emittable_record(cli_database):
    """A valid exercise with the same name shape: counted, exit 1, and the read does refuse."""
    from derived_records import DAY, store
    from interpretation_records import exercise

    from app.services.umay.codex_health import read_health

    name = _hex_name(3)
    window = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}

    async def seed_and_read():
        await store(cli_database, "exercise", exercise("valid") | {"name": name})
        return await read_health(cli_database, {"action": "sessions", **window})

    assert asyncio.run(seed_and_read())["code"] == "evidence_form_unsupported"
    result = RUNNER.invoke(cli.app, ["umay-readiness"])
    assert result.exit_code == 1
    assert "cannot be sent / gönderilemez: exercise: bare_digest: 1" in result.stdout
