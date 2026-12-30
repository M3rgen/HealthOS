"""Exercise H1 with synthetic packages and a watched destination boundary."""

import copy
import errno
import json
import os
import stat
import zlib
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
from itertools import chain
from pathlib import Path
from shutil import copyfileobj
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, Mock
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

import psycopg
import pytest
from sqlalchemy import Column, MetaData, Table, Text
from sqlalchemy.dialects.postgresql import JSONB, dialect
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_verify import (
    STAMP,
    WHEN,
    body,
    package,
    project,
    receipts,
    response,
    rewrite,
    schema,
    sha,
)
from test_package_verify_export import copied_cli as copied_cli

from app.cli import package_preflight as preflight
from app.core.provider_scope import VERSION
from app.db.base import Base
from app.services.archive.package import admission, writer
from app.services.archive.package.catalog import TableClass, project_row
from app.services.archive.package.encode import JsonText, table_schema
from app.services.dashboard_views import package_checks
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection
from app.services.identities import Policy
from app.services.providers import ARCHIVES, ARCHIVES_WITH_APPLE
from scripts import verify_package as verifier
from scripts.package_target import OfflineInstallation

HEAD = verifier.HEADS[-1]
# Revisions whose packages carry the receipt table (0061 added it; 0062 and 0063 add guards and
# an unexported index only, 0064 another table, 0065 no change to the catalogue, 0066 an index).
RECEIPT_HEADS = frozenset(
    {
        "20261208_0061_package_imports",
        "20261211_0062_plugin_no_replace",
        "20261213_0063_daily_validity",
        "20261227_0064_token_placeholder",
        "20261227_0065_token_rewrite",
        "20261227_0066_weight_provider",
    }
)
# Every test replaces reserve_target, so no installation is ever opened.
_NO_TARGET = cast("OfflineInstallation", object())
RECEIPTS = "package_imports"
MEMBER = "README.txt"


# The comparison context that `healthos export-package` writes with default settings for an archive
# of invented data, with the fixture's clock. It writes daily method /2 (the corrected daily
# values); that is the only field that moved. A genuine /1 package is a separate case below.
EXPORTED_SELECTION = "140a3cc134027b34"
EXPORTED_SCOPE = {
    "parts": [
        {
            "excluded": [
                {"provider": "fit", "reason": "no_daily_reader"},
                {"provider": "apple", "reason": "source_not_selected"},
                {"provider": "manual", "reason": "not_read_by_surface"},
                {"provider": "plugin", "reason": "unavailable_offline"},
            ],
            "included": ["google", "garmin", "demo"],
            "surface": "dashboard_day_values",
        }
    ],
    "version": "provider_scope/1",
}
EXPORTED_PRECEDENCE = {
    "activity": ["GARMIN", "FITBIT", "HEALTH_KIT"],
    "health": ["FITBIT", "GARMIN", "HEALTH_KIT"],
}


def _exported_context():
    return {
        "apple_selected": False,
        "as_of": STAMP.replace("+00:00", "Z"),
        "core_daily_complete": True,
        "include_source_deleted": False,
        "methods": {"daily": "dashboard_selected_days/2", "status": "dashboard_day_status/1"},
        "plugin_daily": "unavailable_offline",
        "reader_ids": ["google", "garmin", "demo"],
        "scope_id": "daily",
        "scope_version": VERSION,
        "selection_key": EXPORTED_SELECTION,
        "timezone": "UTC",
        "unrepresentable_days": [],
    }


def _outer_version(entries, manifest, version="0+unknown"):
    manifest["application"]["version"] = version
    manifest["read_context"] = _exported_context()
    manifest["provider_scope"] = copy.deepcopy(EXPORTED_SCOPE)
    manifest["source_precedence"] = copy.deepcopy(EXPORTED_PRECEDENCE)


def _receipt(counts=b'{"apple_imports":0}', identifier=7):
    return project(
        RECEIPTS,
        id=identifier,
        imported_at=WHEN,
        manifest_sha256=sha256(b"earlier synthetic package").hexdigest(),
        format_version=1,
        source_app_version="0+unknown",
        source_alembic_heads=JsonText(json.dumps([HEAD]).encode()),
        table_counts=JsonText(counts),
        result="passed",
    )


def _pin(path):
    with ZipFile(path) as archive:
        return sha(archive.read("MANIFEST.json"))


async def _fixture(directory, *, rows=None, settings=None, mutate=_outer_version, auxiliary=None):
    path = directory / "history.zip"
    await package(path, rows, settings=settings, auxiliary=auxiliary)
    rewrite(path, mutate)
    return path, _pin(path)


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("pin", "manifest_digest"),
        ("version", "receipt"),
        ("last_receipt", "receipt"),
        ("wide_receipt", "receipt"),
        ("deep_receipt", "receipt"),
        ("exhausted", "receipt"),
        ("replay", "replay_unsupported"),
        ("reader_scope", "replay_unsupported"),
        ("schema", "schema"),
        ("last_member", "member"),
    ],
)
async def test_refusal_has_no_mutating_calls(tmp_path, monkeypatch, case, code):
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    rows, settings = {}, {}
    if case == "last_receipt":
        rows[RECEIPTS] = [_receipt(), _receipt(b'{"apple_imports":0,"apple_imports":0}', 8)]
    if case == "wide_receipt":
        rows[RECEIPTS] = [_receipt(b'{"apple_imports":"' + b"x" * 20_000_000 + b'"}')]
    if case == "deep_receipt":
        rows[RECEIPTS] = [_receipt(b'{"apple_imports":' + b"[" * 512 + b"0" + b"]" * 512 + b"}")]
    if case == "exhausted":
        rows[RECEIPTS] = [_receipt(identifier=2**63 - 1)]
    if case == "replay":
        settings["replay"] = False

    def mutate(entries, manifest):
        _outer_version(entries, manifest, "private-value" if case == "version" else "0+unknown")
        if case == "reader_scope":
            manifest["read_context"]["scope_version"] = "unreviewed/1"
        if case == "schema":
            schema = json.loads(entries["schema/tables.json"])
            schema["tables"][0]["columns"][0]["nullable"] ^= True
            entries["schema/tables.json"] = json.dumps(schema).encode()

    path, pin = await _fixture(tmp_path, rows=rows, settings=settings, mutate=mutate)
    if case == "pin":
        pin = "0" * 64
    if case == "last_member":
        # Keep the original ZIP and its manifest, but replace the last data member's digest.
        def bad_digest(entries, manifest):
            _outer_version(entries, manifest)
            manifest["members"][-1]["sha256"] = "0" * 64

        rewrite(path, bad_digest, refresh=False)
        pin = _pin(path)
    if case in {
        "version",
        "last_receipt",
        "wide_receipt",
        "deep_receipt",
        "exhausted",
        "replay",
        "reader_scope",
    }:
        assert verifier.verify_package(path, pin).manifest_sha256 == pin
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin):
            pytest.fail("inadmissible package")
    assert failure.value.code == code
    assert "private-value" not in str(failure.value)
    assert str(tmp_path) not in str(failure.value)
    destination.assert_not_called()
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.parametrize("external_pin", [False, True])
async def test_replacement_of_input_does_not_change_verified_bytes(tmp_path, external_pin):
    path, pin = await _fixture(tmp_path, rows={RECEIPTS: [_receipt()]})
    original = tmp_path / "replaced.zip"
    with preflight.verified_package(
        path, tmp_path, expected_manifest_sha256=pin if external_pin else None
    ) as handle:
        path.rename(original)
        path.write_bytes(b"replacement")
        original.write_bytes(b"overwrite of original inode")
        assert handle.manifest_sha256 == pin
        assert handle.external_pin_matched is external_pin
        assert handle.adapter.head == HEAD
        assert handle.comparison.context["as_of"] == STAMP.replace("+00:00", "Z")
        assert handle.historical_receipts == 1
        with handle.member(MEMBER) as blocks:
            assert b"HealthOS" in b"".join(blocks)
        with pytest.raises(KeyError), handle.member("../outside"):
            pass
    with pytest.raises(preflight.PreflightError) as failure, handle.member(MEMBER):
        pass
    assert failure.value.code == "input_closed"
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.parametrize("failure", [OSError(errno.ENOSPC, "private path"), KeyboardInterrupt()])
async def test_failed_or_cancelled_copy_releases_scratch(tmp_path, monkeypatch, failure):
    path, _ = await _fixture(tmp_path)
    monkeypatch.setattr(preflight, "copy_input", Mock(side_effect=failure))
    kind = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else preflight.PreflightError
    with pytest.raises(kind), preflight.verified_package(path, tmp_path):
        pass
    assert not list(tmp_path.glob("healthos-import-*"))
    assert path.is_file()


async def test_all_shipped_heads_and_options(tmp_path):
    for head in verifier.HEADS:
        path, pin = await _fixture(
            tmp_path, settings={"head": head, "derived": False, "omit": True}
        )
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.adapter.head == head
            assert not handle.comparison.derived and handle.comparison.omit_location
            assert set(handle.accounting) & {RECEIPTS} == (
                {RECEIPTS} if head in RECEIPT_HEADS else set()
            )
            for table, reason in admission.OMISSION_REASONS.items():
                entry = handle.accounting[table]
                assert (entry.packaged, entry.retained, entry.skipped, entry.reason) == (
                    0,
                    0,
                    0,
                    reason,
                )


async def test_partial_member_consumer_still_checks_digest(tmp_path, monkeypatch):
    path, pin = await _fixture(tmp_path)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        original = verifier.Archive.blocks

        def damaged(archive, name):
            yield from original(archive, name)
            if name == MEMBER:
                raise verifier.VerificationError("member")

        monkeypatch.setattr(verifier.Archive, "blocks", damaged)
        with pytest.raises(preflight.PreflightError) as failure, handle.member(MEMBER):
            pass
        assert failure.value.code == "member"


def test_fifo_is_refused_without_blocking(tmp_path):
    import os

    path = Path(tmp_path) / "fifo"
    os.mkfifo(path)
    with pytest.raises(preflight.PreflightError), preflight.verified_package(path, tmp_path):
        pytest.fail("special file opened")


# Fields the destination requires but the token mask projects as nullable.
_COMPLETE_EXCHANGE = {"attempt": 0, "complete": True, "headers": JsonText(b"{}")}


def _traces():
    owner, rows = receipts()
    responses = rows["garmin_api_responses"]
    # Row 11 keeps the archived redacted placeholder body.
    responses[0].update(id=11, **_COMPLETE_EXCHANGE)
    responses[1].update(id=101, status_code=200)
    responses.extend(
        [
            project(
                "garmin_api_responses",
                id=27,
                kind="activity",
                method="GET",
                path="/invented",
                request_sha256=sha(b"GET /invented"),
                body=body(b"content"),
                body_sha256=sha(b"content"),
                body_size=7,
                **_COMPLETE_EXCHANGE,
            ),
            {**responses[1], "id": 17},
        ]
    )
    rows["garmin_raw_records"] = [
        project("garmin_raw_records", response_id=11, body_sha256=sha(b"{}")),
    ]
    rows["garmin_record_observations"] = [
        project("garmin_record_observations", response_id=27, raw_record_id=1),
    ]
    rows["plugin_import_operations"] = [
        project(
            "plugin_import_operations",
            id="fixture-import",
            plugin_id=owner["plugin_id"],
            status="incomplete",
        )
    ]
    rows["plugin_observations"] = [
        project(
            "plugin_observations",
            plugin_id=owner["plugin_id"],
            import_id="fixture-import",
            payload_id="inline",
            event="delivery",
            legacy_record_type="record",
            legacy_import_type="import",
            legacy_payload_type="payload",
        )
    ]
    delivery_owner = {**owner, "plugin_id": "fixture.delivery-only"}
    deliveries = [
        {
            **project(
                "plugin_webhook_deliveries",
                plugin_id=plugin_id,
                payload_id=payload,
                status=status,
                import_id="fixture-import" if payload else None,
            ),
            "delivery_id": delivery_id,
        }
        for plugin_id, payload, status, delivery_id in (
            (owner["plugin_id"], "inline", "pending", "first"),
            (delivery_owner["plugin_id"], None, "complete", "second"),
            (delivery_owner["plugin_id"], None, "complete", "third"),
            (owner["plugin_id"], None, "nonce", "fourth"),
        )
    ]
    rows["plugin_webhook_deliveries"] = [
        row
        for delivery in deliveries
        if (row := project_row("plugin_webhook_deliveries", delivery, include_derived=True))
        is not None
    ]
    return rows, {verifier.OWNER: [owner, delivery_owner]}


@pytest.mark.parametrize("case", ["mixed", "all_masked", "zero_skipped"])
async def test_count_projected_traces_with_multiplicity(tmp_path, case):
    rows, auxiliary = _traces()
    responses = rows["garmin_api_responses"]
    if case == "all_masked":
        rows["garmin_api_responses"] = [row for row in responses if row["kind"] == "token"]
        del rows["garmin_raw_records"], rows["garmin_record_observations"]
    if case == "zero_skipped":
        rows["garmin_api_responses"] = [row for row in responses if row["kind"] != "token"]
        rows["plugin_webhook_deliveries"] = []
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        response = handle.accounting["garmin_api_responses"]
        delivery = handle.accounting["plugin_webhook_deliveries"]
        assert response.skipped == (0 if case == "zero_skipped" else 2)
        assert response.retained == (0 if case == "all_masked" else 2)
        assert delivery.skipped == (0 if case == "zero_skipped" else 3)
        assert delivery.retained == 0
        assert handle.accounting["plugin_observations"].retained == 1
        assert handle.accounting["plugin_import_operations"].retained == 1
        with ZipFile(path) as archive:
            tables = json.loads(archive.read("MANIFEST.json"))["tables"]
        for table in tables:
            counts = handle.accounting[table["name"]]
            assert counts.packaged == counts.retained + counts.skipped == table["rows"]
            assert (int(counts.retained_digest, 16) + int(counts.skipped_digest, 16)) % (
                1 << 256
            ) == int(table["content_digest"], 16)


@pytest.mark.parametrize("child", ["garmin_raw_records", "garmin_record_observations"])
async def test_retained_foreign_key_to_mask_refuses_before_reservation(
    tmp_path, monkeypatch, child
):
    rows, auxiliary = _traces()
    rows[child][0]["response_id"] = 101

    def child_first(entries, manifest):
        _outer_version(entries, manifest)
        schema = json.loads(entries["schema/tables.json"])
        for descriptors in (schema["tables"], manifest["tables"]):
            descriptors.sort(key=lambda descriptor: descriptor["name"] != child)
        entries["schema/tables.json"] = verifier.compact(schema)

    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary, mutate=child_first)
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path):
            pytest.fail("omitted parent admitted")
    assert failure.value.code == "retained_parent_missing"
    destination.assert_not_called()


async def test_mask_requires_exact_sql_null_marker_and_owner_binding(tmp_path):
    rows, auxiliary = _traces()

    def malformed(entries, manifest):
        _outer_version(entries, manifest)
        [table] = [row for row in manifest["tables"] if row["name"] == "garmin_api_responses"]
        [part] = [name for name in table["members"] if name.endswith(".jsonl")]
        lines = entries[part].splitlines()
        index = next(i for i, line in enumerate(lines) if json.loads(line)["id"] == 101)
        before = lines[index]
        row = json.loads(before)
        del row["$sql_null"]
        lines[index] = verifier.compact(row)
        entries[part] = b"".join(line + b"\n" for line in lines)
        total = int(table["content_digest"], 16) - int(sha(before), 16) + int(sha(lines[index]), 16)
        table["content_digest"] = f"{total % (1 << 256):064x}"

    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary, mutate=malformed)
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    with (
        pytest.raises(preflight.PreflightError) as failure,
        preflight.verified_package(path, tmp_path),
    ):
        pass
    assert failure.value.code == "garmin_mask"
    auxiliary[verifier.OWNER].pop()
    path, _ = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary)
    with (
        pytest.raises(preflight.PreflightError) as failure,
        preflight.verified_package(path, tmp_path),
    ):
        pass
    assert failure.value.code == "fk"


# Unit G, part Pa: one field of an otherwise valid current context, each refused before any
# target and never replaced by current settings.
_CONTEXT_EDITS = {
    # Exactly what the parent exporter wrote before unit G: the old daily method.
    "parent_v1": [(("read_context", "methods", "daily"), "dashboard_selected_days/1")],
    "status_method": [(("read_context", "methods", "status"), "dashboard_day_status/2")],
    "scope_id": [(("read_context", "scope_id"), "weekly")],
    # A valid other policy under the exported selection key.
    "policy": [(("source_precedence", "health"), ["GARMIN", "FITBIT", "HEALTH_KIT"])],
    "reader_order": [(("read_context", "reader_ids"), ["garmin", "google", "demo"])],
    # Declared consistently: incomplete core coverage and the civil day it could not check.
    "core_incomplete": [
        (("read_context", "core_daily_complete"), False),
        (
            ("read_context", "unrepresentable_days"),
            [{"first": "9999-12-31", "last": "9999-12-31", "reason": "civil_day_unrepresentable"}],
        ),
    ],
}


def _without_reproducible_context(case):
    def mutate(entries, manifest):
        _outer_version(entries, manifest)
        context = manifest["read_context"]
        if case == "fixture_context":
            # The writer fixture's context: no daily method, readers, coverage or scope.
            kept = ("as_of", "timezone", "scope_version", "apple_selected")
            manifest["read_context"] = {key: context[key] for key in kept} | {
                "include_source_deleted": False,
                "reader_ids": [],
                "methods": {},
            }
            manifest["provider_scope"], manifest["source_precedence"] = {}, {}
        if case == "unknown_method":
            context["methods"]["daily"] = "dashboard_selected_days/99"
        for path, value in _CONTEXT_EDITS.get(case, ()):
            *parents, name = path
            target = manifest
            for key in parents:
                target = target[key]
            target[name] = copy.deepcopy(value)
        if case == "missing_method":
            del context["methods"]["status"]
        if case == "timezone":
            context["timezone"] = "Invented/Nowhere"
        if case == "coverage":
            for key in ("scope_id", "plugin_daily", "core_daily_complete"):
                del context[key]
        if case == "readers":
            context["reader_ids"] = ["google"]
        if case == "selection":
            context["selection_key"] = "0" * len(EXPORTED_SELECTION)
        if case == "extra_field":
            context["unreviewed"] = True
        if case == "provider_scope":
            manifest["provider_scope"]["parts"][0]["included"] = []
        if case == "precedence":
            manifest["source_precedence"] = {"activity": [], "health": []}

    return mutate


@pytest.mark.parametrize(
    "case",
    [
        "fixture_context",
        "unknown_method",
        "parent_v1",
        "status_method",
        "scope_id",
        "policy",
        "reader_order",
        "core_incomplete",
        "missing_method",
        "timezone",
        "coverage",
        "readers",
        "selection",
        "extra_field",
        "provider_scope",
        "precedence",
    ],
)
async def test_daily_comparison_context_must_be_reproducible(tmp_path, monkeypatch, case):
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    mutate = _without_reproducible_context(case)
    path, pin = await _fixture(tmp_path, rows={RECEIPTS: [_receipt()]}, mutate=mutate)
    assert verifier.verify_package(path, pin).comparison_version == "healthos-derived/2"
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin):
            pytest.fail("unreproducible daily comparison admitted")
    assert failure.value.code == "replay_unsupported"
    destination.assert_not_called()
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.parametrize("spelling", ["moved", "respelled"])
async def test_daily_context_as_of_is_the_snapshot_instant(tmp_path, monkeypatch, spelling):
    """A moved as-of is a structural scope error before any target; the same instant spelled
    another way is the same context (PackageDayContext.from_package keeps the spelling)."""
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)

    def mutate(entries, manifest):
        _outer_version(entries, manifest)
        when = STAMP.replace("+00:00", "Z")
        assert manifest["read_context"]["as_of"] == when
        manifest["read_context"]["as_of"] = (
            when.replace("12:00:00", "12:00:01") if spelling == "moved" else STAMP
        )

    path, pin = await _fixture(tmp_path, rows={RECEIPTS: [_receipt()]}, mutate=mutate)
    if spelling == "moved":
        with pytest.raises(verifier.VerificationError) as structural:
            verifier.verify_package(path, pin)
        assert structural.value.code == "scope"
        with pytest.raises(preflight.PreflightError) as failure:
            with preflight.preflight_package(
                path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin
            ):
                pytest.fail("moved as-of admitted")
        assert failure.value.code == "scope"
        destination.assert_not_called()
    else:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.comparison.context["as_of"] == STAMP
    assert not list(tmp_path.glob("healthos-import-*"))


# Invented: a selected /13 day under a 16-hex-digit selection key, as 0058/0059 wrote them.
HISTORICAL_SELECTED = "source-daily/13:0123456789abcdef"


async def _limited_day(sessions, monkeypatch, case):
    """A source day the current exporter can only retain or report: by its genuine cause."""
    from datetime import date

    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.models.derived import DerivedDay
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import derived
    from app.services.interpretation.canonical_daily import METHOD

    day = date(2026, 9, 29)
    settings = Settings(_env_file=None)
    async with sessions.begin() as session:
        if case in ("historical_12", "historical_13"):
            # What an earlier revision's reader registered: a canonical /12 or selected /13 day.
            method = "source-daily/12" if case == "historical_12" else HISTORICAL_SELECTED
            with monkeypatch.context() as old_reader:
                old_reader.setattr(derived, "METHOD", method)
                await derived.register_range(session, day, day, "UTC")
        elif case == "selected_15":
            # A warmed active selection: the current selected method under today's key.
            context = selected_build_context(settings)
            await derived.register_range(session, day, day, "UTC", context=context)
        elif case == "error_14":
            await derived.register_range(session, day, day, "UTC")
            current = await session.get(DerivedDay, (day, "UTC", METHOD))
            current.built_revision = current.revision
            current.result = {
                "build_error": {"reason_codes": [derived.BUILD_FAILED], "error_type": "ValueError"}
            }
    if case == "selected_15":
        assert await derived.build_range(sessions, day, day, "UTC", context=context) == 1
    return daily_checks(settings)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("historical_12", "derived_day_method"),
        ("historical_13", "derived_day_method"),
        ("selected_15", "derived_day_method"),
        ("error_14", "derived_day_error"),
    ],
)
async def test_declared_daily_limitation_keeps_integrity_and_refuses_replay(
    package_sessions, copied_cli, tmp_path, monkeypatch, case, reason
):
    """A current /2 package from a source holding a historical or selected day, a failed build
    or an unproved fallback: the verifier still checks its integrity, the loader refuses it
    before any target and the limitation's own reason stays in the manifest."""
    from app.services.archive.package import export

    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    checks = await _limited_day(package_sessions, monkeypatch, case)
    path = tmp_path / "limited.zip"
    async with package_sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(session, file, export.ExportOptions(), checks)
    pin = _pin(path)
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/2"
    assert [
        (item["table"], item["reason"], item["rows"]) for item in manifest["replay_limitations"]
    ] == [("derived_days", reason, 1)]
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin):
            pytest.fail("limited daily replay admitted")
    assert failure.value.code == "replay_unsupported"
    destination.assert_not_called()
    assert not list(tmp_path.glob("healthos-import-*"))


async def test_exported_comparison_context_is_admitted(tmp_path):
    path, pin = await _fixture(tmp_path, rows={RECEIPTS: [_receipt()]})
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        assert handle.comparison.context["selection_key"] == EXPORTED_SELECTION
        assert handle.comparison.context["methods"]["daily"] == "dashboard_selected_days/2"
        assert handle.comparison.precedence["health"] == tuple(EXPORTED_PRECEDENCE["health"])


def _unstorable(case):
    rows, auxiliary = _traces()
    [ordinary] = [row for row in rows["garmin_api_responses"] if row["id"] == 27]
    if case == "sql_null_headers":
        ordinary["headers"] = None
    if case == "null_attempt":
        ordinary["attempt"] = None
    if case == "null_complete":
        ordinary["complete"] = None
    if case == "wide_integer":
        ordinary["status_code"] = 2**31
    if case == "long_text":
        # garmin_api_responses.method is String(8).
        ordinary.update(method="INVENTION", request_sha256=sha(b"INVENTION /invented"))
    if case == "json_null_headers":
        ordinary["headers"] = JsonText(b"null")
    return rows, auxiliary


@pytest.mark.parametrize(
    "case", ["sql_null_headers", "null_attempt", "null_complete", "wide_integer", "long_text"]
)
async def test_retained_row_must_fit_the_destination(tmp_path, monkeypatch, case):
    rows, auxiliary = _unstorable(case)
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary)
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin):
            pytest.fail("unstorable retained row admitted")
    assert failure.value.code == "unrepresentable"
    assert "INVENTION" not in str(failure.value) and "2147483648" not in str(failure.value)
    assert "Korunan" in str(failure.value) and "Retained" in str(failure.value)
    destination.assert_not_called()


@pytest.mark.parametrize(("attempt", "admitted"), [(2**31 - 1, True), (2**31, False)])
async def test_integer_width_applies_to_every_retained_table(
    tmp_path, monkeypatch, attempt, admitted
):
    # raw_api_responses.attempt is a PostgreSQL integer; the wire integer is 64-bit.
    row = {**response(1, b"invented"), "attempt": attempt}
    path, pin = await _fixture(tmp_path, rows={"raw_api_responses": [row]})
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    if admitted:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.accounting["raw_api_responses"].retained == 1
        return
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path):
            pytest.fail("unstorable retained row admitted")
    assert failure.value.code == "unrepresentable"
    destination.assert_not_called()


async def test_json_null_headers_are_a_stored_value(tmp_path):
    rows, auxiliary = _unstorable("json_null_headers")
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=auxiliary)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        assert handle.accounting["garmin_api_responses"].retained == 2


@pytest.mark.parametrize(
    ("count", "admitted"),
    [
        (b"-0", True),
        (b"0", True),
        (b"9223372036854775807", True),
        (b"-1", False),
        (b"-00", False),
        (b"01", False),
        (b"0.0", False),
        (b"1e2", False),
        (b"true", False),
        (b"9223372036854775808", False),
        (b'0,"apple_imports":0', False),
    ],
)
async def test_historical_count_uses_receipt_integer_semantics(
    tmp_path, monkeypatch, count, admitted
):
    rows = {RECEIPTS: [_receipt(b'{"apple_imports":' + count + b"}")]}
    path, pin = await _fixture(tmp_path, rows=rows)
    if admitted:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.historical_receipts == 1
        return
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    try:
        verifier.verify_package(path, pin)
    except verifier.VerificationError as error:
        expected = error.code
    else:
        expected = "receipt"
    with pytest.raises(preflight.PreflightError) as failure:
        with preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin):
            pytest.fail("invalid historical count admitted")
    assert failure.value.code == expected
    destination.assert_not_called()


async def test_closing_member_iterator_early_still_checks_digest(tmp_path, monkeypatch):
    path, pin = await _fixture(tmp_path)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        original = verifier.Archive.blocks

        def damaged(archive, name):
            yield from original(archive, name)
            if name == MEMBER:
                raise verifier.VerificationError("member")

        monkeypatch.setattr(verifier.Archive, "blocks", damaged)
        with pytest.raises(preflight.PreflightError) as failure:
            with handle.member(MEMBER) as blocks:
                assert b"HealthOS" in next(blocks)
                # A consumer that stops early must not end the owner's verification.
                if (close := getattr(blocks, "close", None)) is not None:
                    close()
        assert failure.value.code == "member"


@pytest.mark.parametrize("apple", [False, True])
def test_every_written_daily_context_is_reproducible(apple):
    # Whatever the exporter writes for a supported selection, admission can rebuild.
    archives = ARCHIVES_WITH_APPLE if apple else ARCHIVES
    written = package_checks.PackageDayContext(
        WHEN,
        ZoneInfo("Europe/Brussels"),
        ArchiveSelection(archives, CORE),
        Policy(("HEALTH_KIT", "GARMIN"), ("GARMIN",)),
        include_source_deleted=apple,
    )
    context = {**written.manifest([]), "core_daily_complete": True}
    rebuilt = package_checks.PackageDayContext.from_package(
        context, written.scope, written.policy.as_dict()
    )
    assert rebuilt.manifest([]) == written.manifest([]) and rebuilt.scope == written.scope
    assert rebuilt.selection.archives is archives and rebuilt.policy == written.policy
    for incomplete in ({"core_daily_complete": False}, {"unrepresentable_days": [{}]}):
        with pytest.raises(ValueError):
            package_checks.PackageDayContext.from_package(
                context | incomplete, written.scope, written.policy.as_dict()
            )


def _nested(depth):
    return b"[" * depth + b"]" * depth


# H1's nesting bound for JSON columns. PostgreSQL 17.10 with the default 2 MB stack depth
# parsed 16,370 jsonb and 16,372 json levels; the limit depends on the server build.
NESTING = 4096


# Retained wire values that E admits, by destination column. "stored" values must be
# admitted and PostgreSQL 17 stores them; "rejected" values PostgreSQL refuses; "altered"
# values PostgreSQL accepts but stores differently. H1 refuses both of the latter.
# "reformatted" jsonb values PostgreSQL stores, but prints in another spelling, so H2 could
# not read them back as written: admission refuses them as jsonb_form.
# tests/integration/test_pg_package_admission_types.py replays every case on PostgreSQL 17.
STORAGE_CASES = (
    ("text_nul", "apple_imports", "error", rb'"a\u0000b"', "rejected"),
    ("text_lone_high", "apple_imports", "error", rb'"\ud800"', "rejected"),
    ("text_lone_low", "apple_imports", "error", rb'"\udc00x"', "rejected"),
    ("text_high_then_bmp", "apple_imports", "error", rb'"\ud800\u0041"', "rejected"),
    ("text_pair", "apple_imports", "error", rb'"\ud83d\ude00"', "stored"),
    ("text_escaped_backslash", "apple_imports", "error", rb'"a\\u0000b"', "stored"),
    ("varchar_nul", "apple_imports", "filename", rb'"\u0000"', "rejected"),
    ("varchar_full", "apple_imports", "filename", b'"' + rb"\ud83d\ude00" * 255 + b'"', "stored"),
    ("varchar_over", "apple_imports", "filename", b'"' + b"a" * 256 + b'"', "rejected"),
    ("char_full", "plugin_metric_results", "input_digest", b'"' + b"a" * 64 + b'"', "stored"),
    ("char_short", "plugin_metric_results", "input_digest", b'"abc"', "altered"),
    (
        "char_nul",
        "plugin_metric_results",
        "input_digest",
        b'"' + b"a" * 63 + rb'\u0000"',
        "rejected",
    ),
    ("json_nul_escape", "apple_imports", "summary", rb'{"a":"\u0000"}', "stored"),
    # PostgreSQL's json type checks only escape syntax; jsonb converts and refuses these.
    ("json_lone_high", "apple_imports", "summary", rb'{"a":"\ud800"}', "stored"),
    ("json_lone_low_key", "apple_imports", "summary", rb'{"\udc00":1}', "stored"),
    ("json_pair", "apple_imports", "summary", rb'{"a":"\ud83d\ude00"}', "stored"),
    ("json_exponent", "apple_imports", "summary", b"[1e1001]", "stored"),
    ("json_null", "apple_imports", "summary", b"null", "stored"),
    ("json_depth_limit", "apple_imports", "summary", _nested(NESTING), "stored"),
    ("json_depth_50000", "apple_imports", "summary", _nested(50000), "rejected"),
    ("jsonb_nul_escape", "raw_source_sightings", "data_source", rb'{"a":"\u0000"}', "rejected"),
    ("jsonb_lone_high", "raw_source_sightings", "data_source", rb'{"a":"\ud800"}', "rejected"),
    ("jsonb_pair", "raw_source_sightings", "data_source", rb'{"a":"\ud83d\ude00"}', "reformatted"),
    ("jsonb_pair_literal", "raw_source_sightings", "data_source", '{"a":"😀"}'.encode(), "stored"),
    ("jsonb_null", "raw_source_sightings", "data_source", b"null", "stored"),
    ("jsonb_exponent_1001", "raw_source_sightings", "data_source", b"[1e1001]", "reformatted"),
    ("jsonb_weight_max", "raw_source_sightings", "data_source", b"[9.9e131071]", "reformatted"),
    ("jsonb_weight_over", "raw_source_sightings", "data_source", b"[1e131072]", "rejected"),
    ("jsonb_scale_max", "raw_source_sightings", "data_source", b"[0.1e-16382]", "reformatted"),
    ("jsonb_scale_over", "raw_source_sightings", "data_source", b"[1.5e-16383]", "rejected"),
    ("jsonb_zero_scale_over", "raw_source_sightings", "data_source", b"[0e-16384]", "rejected"),
    (
        "jsonb_zero_exponent",
        "raw_source_sightings",
        "data_source",
        b"[0e1073741823]",
        "reformatted",
    ),
    ("jsonb_exponent_syntax", "raw_source_sightings", "data_source", b"[0e1073741824]", "rejected"),
    (
        "jsonb_digits_131072",
        "raw_source_sightings",
        "data_source",
        b"[" + b"9" * 131072 + b"]",
        "stored",
    ),
    (
        "jsonb_digits_131073",
        "raw_source_sightings",
        "data_source",
        b"[" + b"9" * 131073 + b"]",
        "rejected",
    ),
    (
        "jsonb_fraction_16383",
        "raw_source_sightings",
        "data_source",
        b"[0." + b"1" * 16383 + b"]",
        "stored",
    ),
    (
        "jsonb_fraction_16384",
        "raw_source_sightings",
        "data_source",
        b"[0." + b"1" * 16384 + b"]",
        "rejected",
    ),
    ("jsonb_depth_limit", "raw_source_sightings", "data_source", _nested(NESTING), "stored"),
    ("jsonb_depth_50000", "raw_source_sightings", "data_source", _nested(50000), "rejected"),
    ("numeric_infinity", "manual_measurements", "value", b'"Infinity"', "rejected"),
    ("numeric_minus_infinity", "manual_measurements", "value", b'"-Infinity"', "rejected"),
    ("numeric_nan", "manual_measurements", "value", b'"NaN"', "stored"),
    ("numeric_max", "manual_measurements", "value", b'"99999999.9999"', "stored"),
    ("numeric_min", "manual_measurements", "value", b'"-99999999.9999"', "stored"),
    ("float_underflow", "plugin_metric_results", "value", b"1e-400", "rejected"),
    ("float_zero_exponent", "plugin_metric_results", "value", b"0e-400", "stored"),
    ("float_denormal", "plugin_metric_results", "value", b"5e-324", "stored"),
    ("float_max", "plugin_metric_results", "value", b"1.7976931348623157e308", "stored"),
    ("float_nan", "plugin_metric_results", "value", b'"NaN"', "stored"),
    ("float_minus_infinity", "plugin_metric_results", "value", b'"-Infinity"', "stored"),
    (
        "timestamp_min",
        "apple_imports",
        "export_date",
        b'"0001-01-01T00:00:00.000000+00:00"',
        "stored",
    ),
    (
        "timestamp_max",
        "apple_imports",
        "export_date",
        b'"9999-12-31T23:59:59.999999+00:00"',
        "stored",
    ),
    ("date_min", "plan_state", "start_date", b'"0001-01-01"', "stored"),
    ("date_max", "plan_state", "start_date", b'"9999-12-31"', "stored"),
    ("smallint_max", "plugin_metric_results", "format_version", b"32767", "stored"),
    ("smallint_over", "plugin_metric_results", "format_version", b"32768", "rejected"),
    ("integer_max", "plan_state", "schema_version", b"2147483647", "stored"),
    ("integer_over", "plan_state", "schema_version", b"2147483648", "rejected"),
    ("bigint_min", "apple_imports", "bytes_read", b"-9223372036854775808", "stored"),
)


_WIRE_MARK = "invented-wire-placeholder"
# Digest columns are character(64); the exporter reads them at their full width.
_FULL_WIDTH = {
    name: sha(name.encode())
    for name in ("owner_key", "release_digest", "window_key", "input_digest", "result_digest")
}


def _wire_value(table_name, column, token):
    # Replace one column's wire token in the table's only row and keep E's table digest.
    def mutate(entries, manifest):
        _outer_version(entries, manifest)
        [table] = [row for row in manifest["tables"] if row["name"] == table_name]
        [part] = [name for name in table["members"] if name.endswith(".jsonl")]
        [before] = entries[part].splitlines()
        row = json.loads(before)
        row[column] = _WIRE_MARK
        if column in row.get("$sql_null", ()):
            row["$sql_null"].remove(column)
            if not row["$sql_null"]:
                del row["$sql_null"]
        after = verifier.compact(row).replace(json.dumps(_WIRE_MARK).encode(), token)
        entries[part] = after + b"\n"
        total = int(table["content_digest"], 16) - int(sha(before), 16) + int(sha(after), 16)
        table["content_digest"] = f"{total % (1 << 256):064x}"

    return mutate


_UNREPRESENTABLE = (
    "Retained row cannot be stored at its source revision / "
    "Korunan satır kaynak sürümünde saklanamıyor"
)


async def _value_fixture(tmp_path, table, column, lexical):
    return await _fixture(
        tmp_path,
        rows={table: [project(table)]},
        mutate=_wire_value(table, column, lexical) if lexical is not None else _outer_version,
    )


def _assert_admission(path, pin, tmp_path, monkeypatch, table, refusal=None, *, retained=1):
    if refusal == "limit":
        assert _pin(path) == pin
        with pytest.raises(verifier.VerificationError) as verified:
            verifier.verify_package(path, pin)
        assert verified.value.code == "limit"
    else:
        assert verifier.verify_package(path, pin).manifest_sha256 == pin
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    if refusal is None:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.accounting[table].retained == retained
    else:
        with pytest.raises(preflight.PreflightError) as failure:
            with preflight.preflight_package(
                path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin
            ):
                pytest.fail("inadmissible package")
        message = _UNREPRESENTABLE if refusal == "unrepresentable" else verifier.MESSAGES[refusal]
        assert (failure.value.code, str(failure.value)) == (refusal, message)
    destination.assert_not_called()
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("table", "column", "lexical", "refusal"),
    [
        pytest.param(
            "apple_imports", "error", b'"' + rb"\ud83d\ude00" * 32 + b'"', None, id="text-at"
        ),
        pytest.param(
            "apple_imports",
            "error",
            b'"' + rb"\ud83d\ude00" * 32 + b'x"',
            "unrepresentable",
            id="text-over",
        ),
        pytest.param("apple_imports", "summary", b'"' + rb"\u0061" * 21 + b'"', None, id="json-at"),
        pytest.param(
            "apple_imports",
            "summary",
            b'"' + rb"\u0061" * 21 + b'x"',
            "unrepresentable",
            id="json-over",
        ),
        pytest.param(
            "raw_source_sightings",
            "data_source",
            b'"' + rb"\u0001" * 21 + b'"',
            None,
            id="jsonb-at",
        ),
        pytest.param(
            "raw_source_sightings",
            "data_source",
            b'"' + rb"\u0001" * 21 + b'x"',
            "unrepresentable",
            id="jsonb-over",
        ),
        pytest.param("apple_imports", "summary", rb'"\ud800"', None, id="json-lone-surrogate"),
        pytest.param("raw_source_sightings", "data_source", None, None, id="sql-null"),
    ],
)
async def test_retained_field_byte_limit(tmp_path, monkeypatch, table, column, lexical, refusal):
    monkeypatch.setattr(admission, "_FIELD_BYTES", 128, raising=False)
    path, pin = await _value_fixture(tmp_path, table, column, lexical)
    if lexical is None:
        assert column in _only_row(path, table)["$sql_null"]
    _assert_admission(path, pin, tmp_path, monkeypatch, table, refusal)


def _only_row(path, table):
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        [layout] = [item for item in manifest["tables"] if item["name"] == table]
        [part] = [name for name in layout["members"] if name.endswith(".jsonl")]
        [line] = archive.read(part).splitlines()
    return json.loads(line)


@pytest.mark.timeout(10)
def test_retained_field_byte_limit_production_value():
    assert admission._FIELD_BYTES == 1_073_741_819


def _assert_row_boundary(path, pin, tmp_path, monkeypatch, table, cap):
    monkeypatch.setattr(admission, "_ROW_BYTES", cap, raising=False)
    _assert_admission(path, pin, tmp_path, monkeypatch, table)
    monkeypatch.setattr(admission, "_ROW_BYTES", cap - 1, raising=False)
    _assert_admission(path, pin, tmp_path, monkeypatch, table, "unrepresentable")


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("column", "lexical", "cap"),
    [
        pytest.param("error", b'"' + rb"\ud83d\ude00" * 32 + b'"', 756, id="escaped-text"),
        pytest.param("error", ('"' + "😀" * 32 + '"').encode(), 756, id="literal-text"),
        pytest.param("summary", b'"' + rb"\u0061" * 21 + b'"', 754, id="lexical-json"),
        pytest.param("filename", None, 1649, id="nullable-varchar"),
        pytest.param("error", b'""', 628, id="empty-text"),
    ],
)
async def test_retained_row_text_and_json_boundary(tmp_path, monkeypatch, column, lexical, cap):
    table = "apple_imports"
    if column == "filename":
        row = project(table, filename="😀" * 255, error="x")
        path, pin = await _fixture(tmp_path, rows={table: [row]})
        assert len(_only_row(path, table)[column].encode()) == 1020
    else:
        path, pin = await _value_fixture(tmp_path, table, column, lexical)
        if column == "summary":
            assert len(lexical) == 128
            assert _only_row(path, table)["error"] is None
        else:
            assert len(_only_row(path, table)[column].encode()) == (0 if lexical == b'""' else 128)
    _assert_row_boundary(path, pin, tmp_path, monkeypatch, table, cap)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("size", "split", "cap"),
    [
        pytest.param(96, False, 963, id="single-extents"),
        pytest.param(96, True, 963, id="joined-extents"),
        pytest.param(0, False, 771, id="empty-and-null"),
    ],
)
async def test_retained_row_sums_joined_bodies(tmp_path, monkeypatch, size, split, cap):
    table = "raw_api_responses"
    request = body(b"y" * size) if size else None
    with monkeypatch.context() as patch:
        if split:
            patch.setattr(writer, "_SEGMENT_BYTES", 64)
        path, pin = await _fixture(
            tmp_path, rows={table: [response(1, b"x" * size, request=request)]}
        )
    row = _only_row(path, table)
    if split:
        for column in ("body", "request_body"):
            lengths = [extent["size"] for extent in row[column]["$body_parts"]]
            assert len(lengths) >= 2 and max(lengths) <= 64
            assert sum(lengths) == 96
    else:
        assert row["body"]["$body"]["size"] == size
        if size:
            assert row["request_body"]["$body"]["size"] == size
        else:
            assert row["request_body"] is None
    _assert_row_boundary(path, pin, tmp_path, monkeypatch, table, cap)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("lexical", "span_size", "encoded"),
    [
        pytest.param(b"[1]", 3, 21, id="numeric-array"),
        pytest.param(b'"' + rb"\u0001" * 8 + b'"', 50, 16, id="escaped-string"),
        pytest.param(b'"aaaaaaaa"', 10, 16, id="literal-string"),
        pytest.param(None, 4, 0, id="sql-null"),
        pytest.param(b"null", 4, 8, id="json-null"),
    ],
)
async def test_retained_row_charges_jsonb_beside_bytea(
    tmp_path, monkeypatch, lexical, span_size, encoded
):
    table = "webhook_events"
    data = b"x" * 64
    row = project(
        table,
        raw_body=body(data),
        raw_json=None if lexical is None else JsonText(lexical),
        payload_hash=sha(data),
        element_count=0,
        failure_count=0,
    )
    path, pin = await _fixture(tmp_path, rows={table: [row]})
    with ZipFile(path) as archive:
        [part] = [
            name for name in archive.namelist() if f"/{table}/" in name and name.endswith(".jsonl")
        ]
        [line] = archive.read(part).splitlines()
    parsed = verifier.JsonRow(BytesIO(line), len(line), tmp_path)
    span = parsed.columns()["raw_json"]
    assert span.size == span_size
    assert parsed.data(span) == (b"null" if lexical is None else lexical)
    assert ("raw_json" in json.loads(line).get("$sql_null", ())) == (lexical is None)
    _assert_row_boundary(path, pin, tmp_path, monkeypatch, table, 625 + 64 + encoded)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("table", "column", "lexical", "cap"),
    [
        pytest.param("manual_measurements", "value", b'"99999999.9999"', 411, id="declared"),
        pytest.param("context_journal_entries", "score", None, 74296, id="unconstrained-null"),
    ],
)
async def test_retained_row_fixed_width_budget(tmp_path, monkeypatch, table, column, lexical, cap):
    path, pin = await _value_fixture(tmp_path, table, column, lexical)
    assert _only_row(path, table)[column] == (None if lexical is None else "99999999.9999")
    _assert_row_boundary(path, pin, tmp_path, monkeypatch, table, cap)


@pytest.mark.timeout(10)
@pytest.mark.parametrize("case", ["per-row", "omitted"])
async def test_retained_row_budget_is_per_row_and_skips_omissions(tmp_path, monkeypatch, case):
    if case == "per-row":
        table = "apple_imports"
        rows = [project(table, id=identifier, error="x" * 32) for identifier in (1, 2)]
        path, pin = await _fixture(tmp_path, rows={table: rows})
        monkeypatch.setattr(admission, "_ROW_BYTES", 660, raising=False)
        _assert_admission(path, pin, tmp_path, monkeypatch, table, retained=2)
        monkeypatch.setattr(admission, "_ROW_BYTES", 659, raising=False)
        _assert_admission(path, pin, tmp_path, monkeypatch, table, "unrepresentable")
    else:
        table = "garmin_api_responses"
        traces, _ = _traces()
        token = next(row for row in traces[table] if row["kind"] == "token")
        path, pin = await _fixture(tmp_path, rows={table: [token]})
        monkeypatch.setattr(admission, "_ROW_BYTES", 1, raising=False)
        _assert_admission(path, pin, tmp_path, monkeypatch, table, retained=0)
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            counts = handle.accounting[table]
            assert (counts.packaged, counts.retained, counts.skipped) == (1, 0, 1)
            assert handle.external_pin_matched and handle.manifest_sha256 == pin
        assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("name", "sql_type"),
    [pytest.param("error", Text, id="text"), pytest.param("raw_json", JSONB, id="jsonb")],
)
def test_retained_row_budget_stops_during_value(tmp_path, monkeypatch, name, sql_type):
    destination = Table("fixture", MetaData(), Column(name, sql_type))
    bounds = admission._bounds(destination, table_schema(destination, TableClass.RAW, dialect()))
    block_size = verifier.BLOCK
    block = b"x" * block_size
    observed = 0
    original = verifier.JsonRow.string_parts

    def watched(scan):
        nonlocal observed
        for part in original(scan):
            observed += len(part.encode())
            assert observed <= 3 * block_size, "decoded the tail past the row budget"
            yield part

    with (tmp_path / "long-row-value.json").open("w+b") as spool:
        spool.write(b'"' + block[1:])
        spool.write(block)
        spool.write(block)
        spool.write(block[:-1] + b'"')
        size = 4 * block_size
        row = SimpleNamespace(
            row=verifier.JsonRow(spool, size, tmp_path),
            spans={name: verifier.Span(0, size)},
            bodies={},
            sql_null=set(),
        )
        monkeypatch.setattr(admission, "_ROW_BYTES", 273 + block_size, raising=False)
        monkeypatch.setattr(verifier.JsonRow, "string_parts", watched)
        with pytest.raises(preflight.PreflightError) as failure:
            admission._values_fit(row, bounds)
        assert (failure.value.code, str(failure.value)) == ("unrepresentable", _UNREPRESENTABLE)
        assert 0 < observed < size - 2


@pytest.mark.timeout(10)
def test_retained_row_production_charges():
    assert admission._ROW_BYTES == 1_069_547_519
    assert admission._FIELD_BYTES == 1_073_741_819
    bases = {"apple_imports": 605, "raw_api_responses": 684, "webhook_events": 561}
    for table, base in bases.items():
        assert admission._bounds(Base.metadata.tables[table], schema(table, True)).row_base == base
    assert (
        admission._bounds(
            Base.metadata.tables["scalar_metrics"], schema("scalar_metrics", True)
        ).row_base
        == 650
    )

    fixed = {
        "BOOLEAN",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "DATE",
        "TIMESTAMP WITH TIME ZONE",
        "DOUBLE PRECISION",
        "UUID",
    }
    seen_fixed, bare, precisions, counts, tables = set(), set(), set(), set(), set()
    pg = dialect()
    for head in verifier.HEADS:
        adapter = admission._adapter(head, {}, derived=True)
        for name, layout in adapter.tables.items():
            if name == "plugin_webhook_deliveries":
                continue
            destination = adapter.destinations[name]
            assert {column.name for column in layout.columns} == set(destination.c.keys())
            expected = 248
            for column in layout.columns:
                compiled = destination.c[column.name].type.compile(dialect=pg)
                if compiled in fixed:
                    charge = 23
                    seen_fixed.add(compiled)
                elif compiled == "NUMERIC":
                    charge = 73_743
                    bare.add((name, column.name))
                elif compiled.startswith("NUMERIC("):
                    charge = 39
                    precisions.add(column.precision)
                else:
                    assert compiled in {"TEXT", "BYTEA", "JSON", "JSONB"} or compiled.startswith(
                        ("CHAR(", "VARCHAR(")
                    )
                    charge = 25
                assert admission._column_charge(column, compiled) == charge
                expected += charge
            assert admission._bounds(destination, layout).row_base == expected
            counts.add(len(destination.c))
            tables.add(name)
    assert len(tables) == 85
    assert max(counts) == 32
    assert seen_fixed == fixed
    assert bare == {("context_journal_entries", "score")}
    assert max(precisions) == 24


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("size", "request_size", "split", "refusal"),
    [
        pytest.param(128, None, False, None, id="single-at"),
        pytest.param(129, None, False, "unrepresentable", id="single-over"),
        pytest.param(128, None, True, None, id="joined-at"),
        pytest.param(129, None, True, "unrepresentable", id="joined-over"),
        pytest.param(96, 96, True, None, id="two-fields"),
        pytest.param(0, None, False, None, id="empty-and-null"),
    ],
)
async def test_retained_body_byte_limit_is_per_joined_field(
    tmp_path, monkeypatch, size, request_size, split, refusal
):
    monkeypatch.setattr(admission, "_FIELD_BYTES", 128, raising=False)
    table = "raw_api_responses"
    request = None if request_size is None else body(b"y" * request_size)
    with monkeypatch.context() as patch:
        if split:
            patch.setattr(writer, "_SEGMENT_BYTES", 64)
        path, pin = await _fixture(
            tmp_path, rows={table: [response(1, b"x" * size, request=request)]}
        )
    row = _only_row(path, table)
    for column, length in (("body", size), ("request_body", request_size)):
        if length is None:
            assert row[column] is None
        elif split:
            lengths = [part["size"] for part in row[column]["$body_parts"]]
            assert len(lengths) >= 2 and max(lengths) <= 64
            assert sum(lengths) == length
        else:
            assert row[column]["$body"]["size"] == length
    _assert_admission(path, pin, tmp_path, monkeypatch, table, refusal)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("lexical", "budget"),
    [
        pytest.param(b"{}", 4, id="empty-object"),
        pytest.param(b"null", 8, id="root-null"),
        pytest.param(b'"ab"', 10, id="root-string"),
        pytest.param('["😀",null]'.encode(), 16, id="escaped-array-string"),
        pytest.param(b'{"a":[]}', 20, id="empty-child-value"),
        pytest.param(b"[{},[]]", 26, id="empty-array-children"),
        pytest.param(b"[0]", 19, id="zero"),
        pytest.param(b"[1]", 21, id="one"),
        pytest.param(b"[12.34]", 23, id="shifted-groups"),
        pytest.param(b"[1" + b"0" * 131071 + b"]", 21, id="high-weight"),
        pytest.param('{"😀":false}'.encode(), 16, id="escaped-key"),
        pytest.param(b'{"a":[1],"bb":true,"ccc":{"x":"yz"}}', 76, id="mixed-alignment"),
        pytest.param(b"[100000001.0000]", 25, id="interior-zeroes"),
        pytest.param(b"[0." + b"0" * 16383 + b"]", 19, id="high-scale-zero"),
    ],
)
async def test_jsonb_encoded_root_budget(tmp_path, monkeypatch, lexical, budget):
    table = "raw_source_sightings"
    path, pin = await _value_fixture(tmp_path, table, "data_source", lexical)
    monkeypatch.setattr(admission, "_JSONB_BYTES", budget, raising=False)
    _assert_admission(path, pin, tmp_path, monkeypatch, table)
    monkeypatch.setattr(admission, "_JSONB_BYTES", budget - 1, raising=False)
    _assert_admission(path, pin, tmp_path, monkeypatch, table, "unrepresentable")


def _scanner_row(file, size, directory):
    return SimpleNamespace(
        row=verifier.JsonRow(file, size, directory),
        spans={"document": verifier.Span(0, size)},
    )


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("lexical", "budget"),
    [
        pytest.param('{"abcdefgh😀":null}'.encode(), 24, id="key"),
        pytest.param('"abcdef😀z"'.encode(), 19, id="scalar"),
    ],
)
def test_jsonb_encoded_root_budget_across_blocks(tmp_path, monkeypatch, lexical, budget):
    monkeypatch.setattr(verifier, "BLOCK", 8)
    row = _scanner_row(BytesIO(lexical), len(lexical), tmp_path)
    monkeypatch.setattr(admission, "_JSONB_BYTES", budget, raising=False)
    assert admission._document_fits(row, "document", True)
    monkeypatch.setattr(admission, "_JSONB_BYTES", budget - 1, raising=False)
    with pytest.raises(preflight.PreflightError) as failure:
        admission._document_fits(row, "document", True)
    assert (failure.value.code, str(failure.value)) == ("unrepresentable", _UNREPRESENTABLE)


@pytest.mark.timeout(10)
def test_jsonb_encoded_root_budget_stops_reading(tmp_path, monkeypatch):
    block_size = verifier.BLOCK
    block = b"x" * block_size
    with (tmp_path / "long-string.json").open("w+b") as spool:
        spool.write(b'"' + block[1:])
        spool.write(block)
        spool.write(block)
        spool.write(block[:-1] + b'"')
        monkeypatch.setattr(admission, "_JSONB_BYTES", 2 * block_size, raising=False)
        watched = Mock(wraps=spool)
        row = _scanner_row(watched, 4 * block_size, tmp_path)
        observed = None
        try:
            admission._document_fits(row, "document", True)
        except preflight.PreflightError as error:
            observed = error
        assert watched.read.call_count <= 3
        assert isinstance(observed, preflight.PreflightError)
        assert (observed.code, str(observed)) == ("unrepresentable", _UNREPRESENTABLE)
        watched.reset_mock()
        assert admission._document_fits(row, "document", False)
        assert watched.read.call_count == 4


@pytest.mark.timeout(10)
def test_jsonb_encoded_root_budget_production_value():
    assert admission._JSONB_BYTES == 268_435_455


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("cap", "lexical", "refusal"),
    [
        pytest.param("array", b"[null,true,{}]", None, id="array-at"),
        pytest.param("array", b"[null,true,{},1]", "unrepresentable", id="array-over"),
        pytest.param("object", b'{"a":[],"b":false}', None, id="object-at"),
        pytest.param("object", b'{"a":[],"b":false,"c":1}', "unrepresentable", id="object-over"),
        pytest.param(
            "array", b"[[null,null,null],[null,null,null]]", None, id="independent-arrays"
        ),
        pytest.param(
            "object", b'{"a":{"a":1,"b":2},"b":{"a":3,"b":4}}', None, id="independent-objects"
        ),
        pytest.param("array", b"[[null,true,{},1]]", "unrepresentable", id="nested-array-over"),
        pytest.param(
            "object", b'{"a":{"a":[],"b":false,"c":1}}', "unrepresentable", id="nested-object-over"
        ),
    ],
)
async def test_jsonb_direct_child_counts(tmp_path, monkeypatch, cap, lexical, refusal):
    _lower_jsonb_count(monkeypatch, cap)
    table = "raw_source_sightings"
    path, pin = await _value_fixture(tmp_path, table, "data_source", lexical)
    _assert_admission(path, pin, tmp_path, monkeypatch, table, refusal)


def _lower_jsonb_count(monkeypatch, cap):
    name, limit = ("_JSONB_ARRAY_ELEMS", 3) if cap == "array" else ("_JSONB_OBJECT_PAIRS", 2)
    monkeypatch.setattr(admission, name, limit, raising=False)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("cap", "lexical"),
    [
        pytest.param("array", b"[null,true,{},1]", id="array"),
        pytest.param("object", b'{"a":[],"b":false,"c":1}', id="object"),
    ],
)
async def test_jsonb_direct_child_counts_do_not_limit_plain_json(
    tmp_path, monkeypatch, cap, lexical
):
    _lower_jsonb_count(monkeypatch, cap)
    table = "apple_imports"
    path, pin = await _value_fixture(tmp_path, table, "summary", lexical)
    _assert_admission(path, pin, tmp_path, monkeypatch, table)


@pytest.mark.timeout(10)
def test_jsonb_direct_child_counts_and_duplicate_keys(tmp_path, monkeypatch):
    _lower_jsonb_count(monkeypatch, "object")
    at_limit = b'{"a":1,"b":null}'
    above_limit = b'{"a":1,"b":null,"c":true}'
    row = _scanner_row(BytesIO(at_limit), len(at_limit), tmp_path)
    assert admission._document_fits(row, "document", True)
    row = _scanner_row(BytesIO(above_limit), len(above_limit), tmp_path)
    with pytest.raises(preflight.PreflightError) as failure:
        admission._document_fits(row, "document", True)
    assert (failure.value.code, str(failure.value)) == ("unrepresentable", _UNREPRESENTABLE)
    # jsonb keeps one of two equal keys, so a duplicate cannot read back as written. It is
    # refused as soon as the second key is read, before it could count toward the limit.
    duplicate = b'{"a":1,"a":null}'
    row = _scanner_row(BytesIO(duplicate), len(duplicate), tmp_path)
    with pytest.raises(preflight.PreflightError) as failure:
        admission._document_fits(row, "document", True)
    assert failure.value.code == "jsonb_form"


@pytest.mark.timeout(10)
def test_jsonb_direct_child_counts_production_values():
    assert admission._JSONB_ARRAY_ELEMS == 16_777_216
    assert admission._JSONB_OBJECT_PAIRS == 8_388_608


def _float_chunks(prefix, size, suffix):
    yield prefix
    if size is not None:
        remaining = size - len(prefix) - len(suffix)
        while remaining:
            length = min(remaining, 4096)
            yield b"0" * length
            remaining -= length
    if suffix:
        yield suffix


def _write_float_row(destination, before, span, chunks):
    row_digest = sha256()
    size = 0
    for data in chain((before[: span.start],), chunks, (before[span.end :],)):
        destination.write(data)
        row_digest.update(data)
        size += len(data)
    member_digest = row_digest.copy()
    member_digest.update(b"\n")
    destination.write(b"\n")
    return row_digest.hexdigest(), member_digest.hexdigest(), size + 1


async def _float_package(tmp_path, table, chunks):
    template, _ = await _fixture(tmp_path, rows={table: [project(table, **_FULL_WIDTH)]})
    path = tmp_path / "streamed-float.zip"
    with ZipFile(template) as source, ZipFile(path, "w") as target:
        manifest = json.loads(source.read("MANIFEST.json"))
        [layout] = [item for item in manifest["tables"] if item["name"] == table]
        [part] = [name for name in layout["members"] if name.endswith(".jsonl")]
        [before] = source.read(part).splitlines()
        span = verifier.JsonRow(BytesIO(before), len(before), tmp_path).columns()["value"]
        [member] = [item for item in manifest["members"] if item["name"] == part]
        for info in source.infolist():
            if info.filename == "MANIFEST.json":
                break
            with target.open(copy.copy(info), "w") as destination:
                if info.filename == part:
                    row_digest, member["sha256"], member["size"] = _write_float_row(
                        destination, before, span, chunks
                    )
                    total = int(layout["content_digest"], 16) - int(sha(before), 16)
                    layout["content_digest"] = (
                        f"{(total + int(row_digest, 16)) % verifier.MODULUS:064x}"
                    )
                else:
                    with source.open(info) as unchanged:
                        copyfileobj(unchanged, destination, length=4096)
        pin_bytes = verifier.compact(manifest)
        target.writestr(copy.copy(source.getinfo("MANIFEST.json")), pin_bytes)
    return path, sha(pin_bytes)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("prefix", "size", "suffix", "refusal"),
    [
        pytest.param(b"1.", verifier.BLOCK, b"", None, id="block"),
        pytest.param(b"1.", verifier.BLOCK + 1, b"", None, id="block-plus-one"),
        pytest.param(b"1.", 66_002, b"", None, id="review-length"),
        pytest.param(b"1.", verifier.TOKEN_LIMIT, b"", None, id="token-limit"),
        pytest.param(b"1.", verifier.TOKEN_LIMIT + 1, b"", "limit", id="token-limit-plus-one"),
        pytest.param(b"0.", verifier.BLOCK + 1, b"", None, id="long-zero"),
        pytest.param(b"0.", verifier.BLOCK + 1, b"1", "unrepresentable", id="long-underflow"),
        pytest.param(b"1e-400", None, b"", "unrepresentable", id="short-underflow"),
        pytest.param(b"5e-324", None, b"", None, id="denormal"),
        pytest.param(b"0e-400", None, b"", None, id="zero-exponent"),
        pytest.param(b"-0.0", None, b"", None, id="negative-zero"),
        pytest.param(rb'"\u004eaN"', None, b"", None, id="escaped-nan"),
        pytest.param(rb'"\u0049nfinity"', None, b"", None, id="escaped-infinity"),
        pytest.param(rb'"\u002dInfinity"', None, b"", None, id="escaped-minus-infinity"),
    ],
)
async def test_retained_float_lexical_boundary(
    tmp_path, monkeypatch, prefix, size, suffix, refusal
):
    table = "plugin_metric_results"
    path, pin = await _float_package(tmp_path, table, _float_chunks(prefix, size, suffix))
    _assert_admission(path, pin, tmp_path, monkeypatch, table, refusal)


async def _stored_value(tmp_path, monkeypatch, table, column, token):
    values = _FULL_WIDTH if table == "plugin_metric_results" else {}
    path, pin = await _fixture(
        tmp_path,
        rows={table: [project(table, **values)]},
        mutate=_wire_value(table, column, token),
    )
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    try:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            return handle.accounting[table].retained
    except preflight.PreflightError as error:
        destination.assert_not_called()
        assert "Korunan" in str(error) and "Retained" in str(error)
        assert _WIRE_MARK not in str(error)
        return error.code


@pytest.mark.parametrize(
    ("table", "column", "token", "outcome"),
    [case[1:] for case in STORAGE_CASES],
    ids=[case[0] for case in STORAGE_CASES],
)
async def test_retained_value_must_be_storable_in_its_column(
    tmp_path, monkeypatch, table, column, token, outcome
):
    admitted = await _stored_value(tmp_path, monkeypatch, table, column, token)
    expected = {"stored": 1, "reformatted": "jsonb_form"}.get(outcome, "unrepresentable")
    assert admitted == expected


@pytest.mark.parametrize("column", ["apple_imports.summary", "raw_source_sightings.data_source"])
async def test_json_nesting_beyond_the_bound_is_refused(tmp_path, monkeypatch, column):
    # Conservative: PostgreSQL 17.10 parsed four times this depth on its default stack.
    table, name = column.split(".")
    refused = await _stored_value(tmp_path, monkeypatch, table, name, _nested(NESTING + 1))
    assert refused == "unrepresentable"


@pytest.mark.parametrize("leaves", ["normally", "with_other_error"])
async def test_caught_member_read_failure_invalidates_the_handle(tmp_path, monkeypatch, leaves):
    path, pin = await _fixture(tmp_path)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        original = verifier.Archive.blocks

        def damaged(archive, name):
            yield from original(archive, name)
            if name == MEMBER:
                raise verifier.VerificationError("member")

        monkeypatch.setattr(verifier.Archive, "blocks", damaged)
        expected = preflight.PreflightError if leaves == "normally" else LookupError
        with pytest.raises(expected) as failure:
            with handle.member(MEMBER) as blocks:
                # The consumer swallows the verification error, then leaves.
                with pytest.raises(verifier.VerificationError):
                    for _ in blocks:
                        pass
                if leaves == "with_other_error":
                    raise LookupError("consumer")
        if leaves == "normally":
            assert isinstance(failure.value, preflight.PreflightError)
            assert failure.value.code == "member"
        monkeypatch.setattr(verifier.Archive, "blocks", original)
        with pytest.raises(preflight.PreflightError) as later, handle.member(MEMBER):
            pass
        assert later.value.code == "input_closed"


_CLOSED = "Verified package is closed / Doğrulanmış paket kapalı"
_NATIVE_FAILURES = [
    pytest.param(
        OSError(errno.ENOSPC, "invented"),
        "space",
        "Insufficient private scratch space / Özel geçici alan yetersiz",
        id="enospc",
    ),
    pytest.param(
        OSError(errno.EIO, "invented"),
        "io",
        "Package or scratch I/O failed / Paket veya geçici alan okunamadı",
        id="eio",
    ),
    pytest.param(zlib.error("invented"), "zip", "Invalid ZIP / Geçersiz ZIP", id="zlib"),
    pytest.param(BadZipFile("invented"), "zip", "Invalid ZIP / Geçersiz ZIP", id="bad-zip"),
    pytest.param(
        EOFError("invented"),
        "member",
        "Member length, CRC or SHA-256 differs / Dosya boyutu, CRC veya SHA-256 özeti farklı",
        id="eof",
    ),
]


def _assert_closed(handle):
    with pytest.raises(preflight.PreflightError) as later, handle.member(MEMBER):
        pass
    assert (later.value.code, str(later.value)) == ("input_closed", _CLOSED)


@pytest.mark.timeout(10)
async def test_member_read_failure_is_terminal_when_close_fails(tmp_path, monkeypatch):
    path, pin = await _fixture(tmp_path)
    original_blocks = verifier.Archive.blocks
    read_error = OSError(errno.EIO, "invented read failure")
    close_attempt = Mock(side_effect=OSError(errno.ENOSPC, "invented close failure"))

    def damaged(archive, name):
        if name != MEMBER:
            yield from original_blocks(archive, name)
            return
        with closing(original_blocks(archive, name)) as source:
            yield next(source)
            raise read_error

    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        descriptor = handle._file

        class CloseFails:
            @property
            def closed(self):
                return descriptor.closed

            def close(self):
                close_attempt()

        proxy = CloseFails()
        with monkeypatch.context() as patch:
            patch.setattr(handle, "_file", proxy)
            patch.setattr(verifier.Archive, "blocks", damaged)
            with pytest.raises(preflight.PreflightError) as failure:
                with handle.member(MEMBER) as blocks:
                    assert b"HealthOS" in next(blocks)
                    with pytest.raises(OSError) as caught:
                        next(blocks)
                    assert caught.value is read_error
            assert (failure.value.code, str(failure.value)) == (
                "io",
                "Package or scratch I/O failed / Paket veya geçici alan okunamadı",
            )
            close_attempt.assert_called_once_with()
            assert handle.read_failed
            assert not descriptor.closed and not proxy.closed
            assert not handle._reading
            patch.setattr(verifier.Archive, "blocks", original_blocks)
            manifest = Mock(wraps=verifier._manifest)
            patch.setattr(verifier, "_manifest", manifest)
            _assert_closed(handle)
            manifest.assert_not_called()
    assert descriptor.closed
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.timeout(10)
@pytest.mark.parametrize(("native", "code", "message"), _NATIVE_FAILURES)
@pytest.mark.parametrize("exit_mode", ["caught", "escaped", "drain", "manifest"])
async def test_native_member_read_failure_is_terminal(
    tmp_path, monkeypatch, native, code, message, exit_mode
):
    path, pin = await _fixture(tmp_path)
    original = verifier.Archive.blocks

    def damaged(archive, name):
        if exit_mode == "manifest" and name == "MANIFEST.json":
            raise native
        yield from original(archive, name)
        if exit_mode != "manifest" and name == MEMBER:
            raise native

    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        # Capture the observed result so the second read is checked even when the first
        # fails to produce its fixed diagnostic.
        observed = None
        with monkeypatch.context() as patch:
            patch.setattr(verifier.Archive, "blocks", damaged)
            try:
                with handle.member(MEMBER) as blocks:
                    assert b"HealthOS" in next(blocks)
                    if exit_mode == "caught":
                        with pytest.raises(type(native)) as caught:
                            next(blocks)
                        assert caught.value is native
                        assert list(blocks) == []
                    elif exit_mode == "escaped":
                        next(blocks)
            except Exception as error:
                observed = error
        _assert_closed(handle)
        assert isinstance(observed, preflight.PreflightError)
        assert (observed.code, str(observed)) == (code, message)
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("consumer", "composed"),
    [
        pytest.param(LookupError("consumer"), False, id="lookup-input"),
        pytest.param(OSError(errno.EIO, "consumer"), False, id="os-input"),
        pytest.param(OSError(errno.EIO, "consumer"), True, id="os-composed"),
        pytest.param(verifier.VerificationError("row"), False, id="verifier-input"),
        pytest.param(psycopg.OperationalError("consumer"), True, id="psycopg-composed"),
    ],
)
async def test_consumer_exception_survives_member_failure(
    tmp_path, monkeypatch, consumer, composed
):
    path, pin = await _fixture(tmp_path)
    original = verifier.Archive.blocks
    source = MagicMock()
    native = OSError(errno.EIO, "invented read failure")
    reservation_exit = Mock()

    def damaged(archive, name):
        if name != MEMBER:
            return original(archive, name)
        with closing(original(archive, name)) as member:
            source.__next__.side_effect = [next(member), native, AssertionError("extra drain")]
        return source

    @contextmanager
    def translating_reservation(*args):
        try:
            yield object()
        except (OSError, psycopg.Error):
            raise RuntimeError("reservation translated consumer failure") from None
        except Exception as error:
            reservation_exit(error)
            raise

    monkeypatch.setattr(preflight, "reserve_target", translating_reservation)
    manager = (
        preflight.preflight_package(path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin)
        if composed
        else preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin)
    )
    with pytest.raises(type(consumer)) as escaped, manager as result:
        handle = result[0] if composed else result
        with monkeypatch.context() as patch:
            patch.setattr(verifier.Archive, "blocks", damaged)
            with pytest.raises(type(consumer)) as member_exit:
                with handle.member(MEMBER) as blocks:
                    assert b"HealthOS" in next(blocks)
                    with pytest.raises(OSError):
                        next(blocks)
                    assert handle._file.closed
                    raise consumer
        assert member_exit.value is consumer
        try:
            raise consumer
        finally:
            _assert_closed(handle)
            assert source.__next__.call_count == 2
            source.close.assert_called_once_with()
    assert escaped.value is consumer
    if composed:
        reservation_exit.assert_called_once()
    assert not list(tmp_path.glob("healthos-import-*"))


@pytest.mark.timeout(10)
async def test_consumer_exception_survives_healthy_interrupted_member(tmp_path, monkeypatch):
    path, pin = await _fixture(tmp_path)
    original = verifier.Archive.blocks
    reached = Mock()
    consumer = LookupError("consumer")

    def watched(archive, name):
        yield from original(archive, name)
        if name == MEMBER:
            reached()

    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        monkeypatch.setattr(verifier.Archive, "blocks", watched)
        with pytest.raises(LookupError) as interrupted, handle.member(MEMBER) as blocks:
            assert b"HealthOS" in next(blocks)
            raise consumer
        assert interrupted.value is consumer
        reached.assert_not_called()
        with handle.member(MEMBER) as blocks:
            assert b"HealthOS" in b"".join(blocks)
        reached.assert_called_once_with()


_JSONB_FORM = (
    "Retained JSONB value would not read back as written / "
    "Korunan JSONB değeri yazıldığı gibi geri okunamaz"
)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("lexical", "stored"),
    [
        # PostgreSQL stores and prints these exactly as written (compact).
        pytest.param('{"word":"ü"}'.encode(), True, id="literal-non-ascii"),
        pytest.param(rb'{"a":"\u0001\n\"\\\t"}', True, id="short-and-control-escapes"),
        pytest.param(b'{"b":1,"aa":[1,2.50,-3,0.0,null,true]}', True, id="shorter-key-first"),
        pytest.param(b'{"aa":1,"ab":{"x":1,"y":2}}', True, id="same-length-bytewise"),
        # A reviewer's input: jsonb stores the character, so the escape cannot be read back.
        pytest.param(rb'{"word":"\u00fc"}', False, id="escaped-non-ascii"),
        pytest.param(rb'{"a":"\u0041"}', False, id="escaped-ascii"),
        pytest.param(rb'{"a":"\u000a"}', False, id="long-form-of-short-escape"),
        pytest.param(rb'{"a":"\u001F"}', False, id="uppercase-hex"),
        pytest.param(rb'{"a":"x\/y"}', False, id="escaped-solidus"),
        pytest.param(rb'{"a":"\ud83c\udf3e"}', False, id="escaped-surrogate-pair"),
        pytest.param(b'{"b":1,"a":2}', False, id="keys-out-of-order"),
        pytest.param(b'{"aa":1,"b":2}', False, id="longer-key-first"),
        pytest.param(b'{"a":1,"a":2}', False, id="duplicate-key"),
        pytest.param(b'{"x":{"z":{"b":1,"a":2}}}', False, id="nested-out-of-order"),
        pytest.param(b'{"n":1e2}', False, id="exponent"),
        pytest.param(b'{"n":-0}', False, id="negative-zero"),
        pytest.param(b'{"n":-0.00}', False, id="negative-zero-scaled"),
    ],
)
async def test_jsonb_must_be_in_its_stored_form(tmp_path, monkeypatch, lexical, stored):
    table, column = "raw_source_sightings", "data_source"
    path, pin = await _value_fixture(tmp_path, table, column, lexical)
    assert verifier.verify_package(path, pin).manifest_sha256 == pin
    destination = Mock(side_effect=AssertionError("destination reached"))
    monkeypatch.setattr(preflight, "reserve_target", destination)
    if stored:
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            assert handle.accounting[table].retained == 1
    else:
        with pytest.raises(preflight.PreflightError) as failure:
            with preflight.preflight_package(
                path, _NO_TARGET, tmp_path, expected_manifest_sha256=pin
            ):
                pytest.fail("JSONB value that cannot be read back admitted")
        assert (failure.value.code, str(failure.value)) == ("jsonb_form", _JSONB_FORM)
    destination.assert_not_called()


@pytest.mark.timeout(10)
def test_explicit_import_limits_have_their_own_diagnostics(tmp_path, monkeypatch):
    # Two ordered keys of equal length over the 4,096-byte prefix that differ only after it:
    # PostgreSQL would keep them, but admission cannot order them in bounded memory.
    first, second = b"k" * 4096 + b"a", b"k" * 4096 + b"b"
    lexical = b'{"' + first + b'":1,"' + second + b'":2}'
    row = _scanner_row(BytesIO(lexical), len(lexical), tmp_path)
    with pytest.raises(preflight.PreflightError) as tied:
        admission._document_fits(row, "document", True)
    assert tied.value.code == "jsonb_key_limit"
    assert "4,096" in str(tied.value) and "4.096" in str(tied.value)
    # More distinct plugin owners than the import holds in memory.
    monkeypatch.setattr(admission, "OWNER_LIMIT", 0)
    with pytest.raises(preflight.PreflightError) as owners:
        admission._check_owner_widths(_OwnerArchive(), ["owners.jsonl"], tmp_path)
    assert owners.value.code == "owner_limit"
    assert "4,096" in str(owners.value) and "4.096" in str(owners.value)


class _OwnerArchive:
    """One owner line, as the verified owner member would deliver it."""

    def blocks(self, _name):
        yield b'{"plugin_id":"fixture.owner"}\n'


def _private_scratch(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    return directory


@pytest.mark.timeout(10)
def test_overlapping_runs_keep_their_files_private_and_the_mask_unchanged(tmp_path):
    from scripts import package_target

    previous = os.umask(0o022)
    try:
        first = package_target.private_run(_private_scratch(tmp_path, "a"))
        second = package_target.private_run(_private_scratch(tmp_path, "b"))
        first.__enter__()
        run = second.__enter__()
        # A leaves while B is still open: B's index must stay private.
        first.__exit__(None, None, None)
        with verifier._scratch(run.directory) as (directory, free):
            with closing(verifier._index(directory, free)):
                mode = stat.S_IMODE(os.stat(Path(directory) / "index").st_mode)
        second.__exit__(None, None, None)
        restored = os.umask(0o022)
    finally:
        os.umask(previous)
    assert (oct(mode), oct(restored)) == (oct(0o600), oct(0o022))


@pytest.mark.timeout(10)
def test_the_verifier_index_is_created_exclusively_and_private(tmp_path):
    directory = _private_scratch(tmp_path, "index")
    previous = os.umask(0o022)
    try:
        with closing(verifier._index(directory, 2**30)):
            pass
        assert stat.S_IMODE((directory / "index").stat().st_mode) == 0o600
        # A file already at the index's name is never opened as the index.
        with pytest.raises(FileExistsError):
            verifier._index(directory, 2**30)
    finally:
        os.umask(previous)


@pytest.mark.timeout(10)
@pytest.mark.parametrize("where", ["entry", "exit"])
def test_an_interrupt_at_either_end_of_a_run_leaves_the_process_mask_alone(
    tmp_path, monkeypatch, where
):
    from scripts import package_target

    real_umask, real_fsync = os.umask, os.fsync
    previous = real_umask(0o022)
    try:

        def interrupted_umask(mask):
            # A mask change interrupted right after it happened, as a signal would.
            real_umask(mask)
            raise KeyboardInterrupt

        def interrupted_empty(_directory_fd):
            raise KeyboardInterrupt

        monkeypatch.setattr(package_target.os, "umask", interrupted_umask)
        if where == "exit":
            monkeypatch.setattr(package_target, "_empty_directory", interrupted_empty)
        else:
            calls = []

            def interrupted_fsync(descriptor):
                calls.append(descriptor)
                if len(calls) == 1:  # the root, right after the run directory was made
                    raise KeyboardInterrupt
                return real_fsync(descriptor)

            monkeypatch.setattr(package_target.os, "fsync", interrupted_fsync)
        with pytest.raises(KeyboardInterrupt):
            with package_target.private_run(_private_scratch(tmp_path, "run")):
                pass
        monkeypatch.undo()
        assert real_umask(0o022) == 0o022
    finally:
        real_umask(previous)


async def test_every_file_a_run_creates_is_private_under_an_open_mask(tmp_path, monkeypatch):
    path, pin = await _fixture(tmp_path, rows={RECEIPTS: [_receipt()]})
    scratch = _private_scratch(tmp_path, "scratch")
    real_open, real_mkdir = os.open, os.mkdir
    created = []

    def recording_open(name, flags, mode=0o777, *args, **kwargs):
        if flags & os.O_CREAT:
            created.append(("file", oct(mode)))
        return real_open(name, flags, mode, *args, **kwargs)

    def recording_mkdir(name, mode=0o777, *args, **kwargs):
        created.append(("directory", oct(mode)))
        return real_mkdir(name, mode, *args, **kwargs)

    previous = os.umask(0)
    try:
        monkeypatch.setattr(os, "open", recording_open)
        monkeypatch.setattr(os, "mkdir", recording_mkdir)
        with preflight.verified_package(path, scratch, expected_manifest_sha256=pin):
            pass
        monkeypatch.undo()
    finally:
        os.umask(previous)
    assert ("file", oct(0o600)) in created and ("directory", oct(0o700)) in created
    assert set(created) <= {("file", oct(0o600)), ("directory", oct(0o700))}, created


@pytest.mark.timeout(60)
def test_the_alembic_child_writes_no_bytecode_under_an_open_mask(tmp_path):
    """The candidate's migration child runs the vector migrate() runs. Without -B it would
    write bytecode (0644 files in 0777 cache directories under umask 0)."""
    import subprocess

    from scripts import package_candidate

    cache = tmp_path / "pycache"
    environment = {**os.environ, "PYTHONPYCACHEPREFIX": str(cache)}
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    previous = os.umask(0)
    try:
        result = subprocess.run(  # noqa: S603 - fixed argument vector, no shell
            [*package_candidate.ALEMBIC, "heads"],
            cwd=package_candidate.ROOT,
            env=environment,
            capture_output=True,
            timeout=50,
            check=False,
        )
    finally:
        os.umask(previous)
    assert result.returncode == 0, result.stderr[-2000:]
    written = sorted(str(path) for path in cache.rglob("*")) if cache.exists() else []
    assert written == [], written[:5]
