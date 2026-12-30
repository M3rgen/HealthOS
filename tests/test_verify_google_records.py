"""`healthos verify` on Google raw records whose numbers the database respelled (jsonb).

PostgreSQL jsonb reads ``-0.0`` back as ``0.0`` and a float written with an exponent as an
integer, while the writer hashed the record before storing it. Each test stores the read-back
form beside the writer's digest and marks the test engine as one that respells numbers, as
jsonb does; SQLite keeps the written text, so only the respelling engine has an exception.
"""

import asyncio
import json
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from cli_records import cli_database as cli_database
from sqlalchemy import Text, literal, select
from support.raw_versions import NAME, SPEC, heart_rate, store
from typer.testing import CliRunner

from app.cli import main as cli
from app.core.normalization import payload_hash
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from scripts import restore_archive as restore
from scripts.recovery_resources import RecoveryError
from scripts.verify_package import RESPELLING_POSITIONS

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
GOOGLE_ID = "synthetic-google-point"
SUMMARY = (
    "Verified {} raw records, {} earlier versions, 0 stored Google responses and 0 identity aliases"
)
EMPTY_FAMILIES = [
    f"{family}: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0"
    for family in ("Garmin", "Apple", "Plugin/Eklenti")
]
# Garmin and Apple: a differing record that holds such a number, nothing tried.
NOTE = (
    "The database may have stored some numbers in its own form (-0.0 as 0.0, 1e+16 as "
    "10000000000000000), so these digests cannot be reproduced; a changed record holding "
    "such numbers may be counted here too. / Veritabanı bazı sayıları kendi biçiminde "
    "saklamış olabilir (-0.0'ı 0.0, 1e+16'yı 10000000000000000 olarak); bu yüzden bu kayıt "
    "özetleri yeniden üretilemez; böyle sayılar taşıyan değişmiş bir kayıt da burada sayılabilir."
)
# Google: past the respelling bound, nothing tried.
UNTRIED = (
    "not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden yazılabilir sayı"
)
UNTRIED_NOTE = (
    "The database may have stored numbers in its own form (-0.0 as 0.0, 1e+16 as "
    "10000000000000000); records holding more than 8 such numbers were not tried, so their "
    "digests are neither verified nor refused, and a changed record among them is counted there "
    "too. / Veritabanı sayıları kendi biçiminde saklamış olabilir (-0.0'ı 0.0, 1e+16'yı "
    "10000000000000000 olarak); böyle 8'den çok sayı taşıyan kayıtlar denenmedi, özetleri ne "
    "doğrulandı ne reddedildi; aralarındaki değişmiş bir kayıt da orada sayılır."
)


def _respells(monkeypatch, value: bool) -> None:
    from app.db.dialect import DATABASES

    monkeypatch.setattr(type(DATABASES["sqlite"]), "raw_json_respells_numbers", value)


@pytest.fixture(autouse=True)
def respelling(monkeypatch):
    """The SQLite test engine stands in for jsonb, which respells numbers."""
    _respells(monkeypatch, True)


def _google(checked: int, mismatches: int, untried: int, respelled: int = 0) -> str:
    line = (
        f"Google: checked / denetlenen {checked}, unavailable / erişilemeyen 0, "
        f"mismatches / uyuşmazlık {mismatches}"
    )
    if untried:
        line += f", {UNTRIED} {untried}"
    if respelled:
        line += f", verified after respelling / yeniden yazımla doğrulanan {respelled}"
    return line


def _record(stored: object, written: object, google_id: str = GOOGLE_ID) -> RawHealthData:
    return RawHealthData(
        google_data_point_id=google_id,
        data_type="synthetic",
        raw_json=stored,
        payload_hash=payload_hash(written),
        first_seen_at=STAMP,
        last_seen_at=STAMP,
    )


def _seed(sessions, *rows) -> None:
    async def seed():
        async with sessions.begin() as session:
            session.add_all(rows)

    asyncio.run(seed())


@pytest.mark.parametrize(
    ("original", "stored", "status"),
    [
        pytest.param(-0.0, 0.0, "respelled", id="negative-zero"),
        pytest.param(1e16, 10**16, "respelled", id="large-float"),
        pytest.param(-1e16, -(10**16), "respelled", id="negative-large-float"),
        pytest.param(1.5e300, 15 * 10**299, "respelled", id="huge-float"),
        pytest.param(10**16, 10**16, "verified", id="matching-large-integer"),
        pytest.param(0.0, 0.0, "verified", id="matching-zero"),
        pytest.param(10**16 - 2, 10**16 - 1, "mismatch", id="changed-digit"),
        pytest.param({"before": 0}, {"after": 0}, "mismatch", id="changed-key"),
        pytest.param("1.0", "0.0", "mismatch", id="changed-string"),
    ],
)
def test_verify_google_record_after_storage(cli_database, original, stored, status):
    _seed(cli_database, _record({"nested": [stored]}, {"nested": [original]}))
    result = CliRunner().invoke(cli.app, ["verify"])
    if status == "respelled":
        # Proven to be the writer's body, but not the stored text: its own count, no note.
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        assert result.stdout.splitlines() == [
            SUMMARY.format(0, 0),
            _google(0, 0, 0, respelled=1),
            *EMPTY_FAMILIES,
        ]
    else:
        mismatch = status == "mismatch"
        # Byte for byte what dev printed: no family lines for a Google-only archive.
        assert result.exit_code == int(mismatch), result.output
        assert result.stdout == SUMMARY.format(1, 0) + "\n"
        assert result.stderr.splitlines() == (
            [f"payload hash mismatch: synthetic/{GOOGLE_ID}"] if mismatch else []
        )


def test_mismatch_beside_a_respelled_record_still_fails(cli_database):
    _seed(
        cli_database,
        _record({"nested": [0.0]}, {"nested": [-0.0]}),
        _record({"value": 61}, {"value": 60}, "synthetic-tampered"),
    )
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stdout.splitlines() == [
        SUMMARY.format(1, 0),
        _google(1, 1, 0, respelled=1),
        *EMPTY_FAMILIES,
    ]
    assert result.stderr.splitlines() == ["payload hash mismatch: synthetic/synthetic-tampered"]


def _mismatch_only(result, google_id: str = GOOGLE_ID) -> None:
    assert result.exit_code == 1, result.output
    assert result.stdout == SUMMARY.format(1, 0) + "\n"
    assert result.stderr.splitlines() == [f"payload hash mismatch: synthetic/{google_id}"]


def test_changed_record_holding_a_zero_is_a_mismatch(cli_database):
    # No respelling of the stored zero reproduces the digest: the value beside it changed.
    _seed(cli_database, _record({"zero": 0.0, "value": 61}, {"zero": -0.0, "value": 60}))
    _mismatch_only(CliRunner().invoke(cli.app, ["verify"]))


def test_changed_value_with_an_added_zero_is_a_mismatch(cli_database):
    # The review's tamper: a heart rate changed from 72 to 180 and "x": 0.0 added.
    written = heart_rate(72)
    changed = heart_rate(180) | {"x": 0.0}
    _seed(cli_database, _record(changed, written))
    _mismatch_only(CliRunner().invoke(cli.app, ["verify"]))


def test_engine_that_keeps_numbers_reports_every_difference(cli_database, monkeypatch):
    # SQLite keeps the written text: a zero that differs from the writer's was changed.
    _respells(monkeypatch, False)
    _seed(cli_database, _record({"nested": [0.0]}, {"nested": [-0.0]}))
    _mismatch_only(CliRunner().invoke(cli.app, ["verify"]))


def _too_many(changed: bool = False, google_id: str = GOOGLE_ID) -> RawHealthData:
    zeros = RESPELLING_POSITIONS + 1
    written = {"zeros": [-0.0] * zeros, "value": 60}
    stored = {"zeros": [0.0] * zeros, "value": 61 if changed else 60}
    return _record(stored, written, google_id)


def test_respelled_and_untried_records_are_counted_apart(cli_database):
    _seed(
        cli_database,
        _too_many(),
        _record({"nested": [0.0]}, {"nested": [-0.0]}, "synthetic-respelled"),
    )
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        SUMMARY.format(0, 0),
        _google(0, 0, 1, respelled=1),
        *EMPTY_FAMILIES,
        UNTRIED_NOTE,
    ]
    # The drill counts only what was not tried.
    assert restore.unreproducible_count(result.stdout.encode()) == 1


@pytest.mark.parametrize("changed", [False, True], ids=["sound", "changed"])
def test_too_many_respellable_numbers_are_not_tried(cli_database, changed):
    # The remaining cost: past RESPELLING_POSITIONS such numbers nothing is tried, so a
    # changed record among them is counted as not tried, never as verified. Its own label,
    # never Garmin's and Apple's "cannot be reproduced"; the exit code stays 0.
    _seed(cli_database, _too_many(changed))
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        SUMMARY.format(0, 0),
        _google(0, 0, 1),
        *EMPTY_FAMILIES,
        UNTRIED_NOTE,
    ]
    assert "cannot be reproduced" not in result.stdout
    assert "yeniden üretilemez" not in result.stdout


def test_untried_label_names_the_respelling_bound():
    from app.cli import archive_commands

    assert f"more than {RESPELLING_POSITIONS} " in UNTRIED
    assert f"{RESPELLING_POSITIONS}'den çok " in UNTRIED
    # The drill repeats the CLI's label and note; it runs alone, without the app.
    assert (archive_commands.UNTRIED, archive_commands.UNTRIED_NOTE) == (UNTRIED, UNTRIED_NOTE)
    assert (restore.VERIFY_UNTRIED, restore.VERIFY_UNTRIED_NOTE) == (UNTRIED, UNTRIED_NOTE)


def _with_offset(offset: object, bpm: int = 60) -> dict:
    record = heart_rate(bpm)
    record["heartRate"]["sampleTime"]["synthetic"] = offset
    return record


async def _earlier_version(sessions, stored: object, written: dict) -> None:
    await store(sessions, heart_rate(61))
    async with sessions.begin() as session:
        raw_id = await session.scalar(select(RawHealthData.id))
        session.add(
            RawHealthDataVersion(
                raw_id=raw_id,
                data_type=SPEC.name,
                google_data_point_id=NAME,
                version=1,
                raw_json=stored,
                payload_hash=payload_hash(written),
                last_seen_at=STAMP,
                source="sync",
            )
        )


@pytest.mark.parametrize(
    ("stored", "written", "status"),
    [
        pytest.param(_with_offset(0.0), _with_offset(-0.0), "respelled", id="respelled"),
        pytest.param(_with_offset(2.5), _with_offset(1.5), "mismatch", id="changed"),
        pytest.param(_with_offset(0.0, 61), _with_offset(-0.0), "mismatch", id="changed-zero"),
    ],
)
def test_earlier_google_version_after_storage(cli_database, stored, written, status):
    asyncio.run(_earlier_version(cli_database, stored, written))
    result = CliRunner().invoke(cli.app, ["verify"])
    if status == "respelled":
        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines() == [
            SUMMARY.format(1, 0),
            _google(1, 0, 0, respelled=1),
            *EMPTY_FAMILIES,
        ]
    else:
        assert result.exit_code == 1, result.output
        assert result.stdout == SUMMARY.format(1, 1) + "\n"
        assert any("version payload hash mismatch" in line for line in result.stderr.splitlines())


WRITTEN = "1.0000000000000002"
# Another decimal for the same double, and a positive number a float decoder reads as 0.0.
CHANGED = "1.0000000000000003"
TINY = "0." + "0" * 323 + "1"
WRITTEN_BODY = {"zero": -0.0, "nested": [float(WRITTEN)]}


def _text(zero: str, number: str, *, repeat: bool = False) -> str:
    member = '"zero": ' + zero
    return "{" + member + (", " + member if repeat else "") + ', "nested": [' + number + "]}"


STORED_TEXT = {
    # The text jsonb keeps for the writer's body: only the zero's sign is gone.
    "honest": _text("0.0", WRITTEN),
    "changed-digit": _text("-0.0", CHANGED),
    "changed-digit-beside-zero": _text("0.0", CHANGED),
    "tiny-for-zero": _text(TINY, WRITTEN),
    "repeated-member": _text("-0.0", WRITTEN, repeat=True),
    "constant": _text("-0.0", "NaN"),
    # No writer stores these; each beside a float zero that jsonb could have respelled.
    "unpaired-surrogate": _text("0.0", '"\\ud800"'),
    "nul": _text("0.0", '"\\u0000"'),
    "leading-zero": _text("0.0", "01"),
    "trailing-content": _text("0.0", WRITTEN) + " true",
}


def _stored_text(label: str, google_id: str = GOOGLE_ID) -> RawHealthData:
    # The stored text as is: a value would be serialized by the ORM.
    record = _record(None, WRITTEN_BODY, google_id)
    record.raw_json = literal(STORED_TEXT[label], Text)
    return record


@pytest.mark.parametrize("label", sorted(STORED_TEXT))
def test_google_record_is_judged_from_its_stored_text(cli_database, label):
    # A float decoder rounds CHANGED to WRITTEN and TINY to 0.0, and keeps one repeated member:
    # each changed text would then hash as the writer's body, directly or after respelling.
    _seed(cli_database, _stored_text(label))
    result = CliRunner().invoke(cli.app, ["verify"])
    if label == "honest":
        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines() == [
            SUMMARY.format(0, 0),
            _google(0, 0, 0, respelled=1),
            *EMPTY_FAMILIES,
        ]
    else:
        _mismatch_only(result)
    for number in (WRITTEN, CHANGED, TINY, "NaN"):
        assert number not in result.output


@pytest.mark.parametrize("label", ["leading-zero", "trailing-content", "repeated-member"])
def test_records_sharing_a_start_are_judged_from_their_stored_text(cli_database, label):
    # The identity checks read every counted body of one start time again; a body no writer
    # produced must stay the one payload mismatch there too.
    first, second = _stored_text(label), _record({"nested": [1]}, {"nested": [1]}, "synthetic-b")
    for record in (first, second):
        record.source_start_time = STAMP
    _seed(cli_database, first, second)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stderr.splitlines() == [f"payload hash mismatch: synthetic/{GOOGLE_ID}"]


@pytest.mark.parametrize(
    "label",
    [
        "changed-digit",
        "changed-digit-beside-zero",
        "tiny-for-zero",
        "repeated-member",
        "unpaired-surrogate",
        "nul",
        # With history the test engine reads the bodies again to compare sources: invalid
        # text must still end as the one mismatch, not as an error of that second reading.
        "leading-zero",
        "trailing-content",
    ],
)
def test_earlier_google_version_is_judged_from_its_stored_text(cli_database, label):
    asyncio.run(_earlier_version(cli_database, literal(STORED_TEXT[label], Text), WRITTEN_BODY))
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stdout == SUMMARY.format(1, 1) + "\n"
    (line,) = result.stderr.splitlines()
    assert line.startswith(f"version payload hash mismatch: {SPEC.name}/{NAME} version 1 ")
    with pytest.raises(RecoveryError) as raised:
        _drill()
    assert raised.value.reason == "verify_failed"


def _drill() -> int | None:
    """The restore drill's core verification with ``healthos verify`` run in process."""

    def job(task, **kwargs):
        if task.role == "release":
            return b'[["rev_fixture"], ["raw_health_data"], []]'
        if task.role == "verify":
            result = CliRunner().invoke(cli.app, ["verify"])
            if result.exit_code:
                raise subprocess.CalledProcessError(result.exit_code, task.program)
            return result.stdout.encode()
        return b""

    def query(statement):
        if statement == restore.RELATIONS_SQL:
            return '[{"schema": "public", "name": "raw_health_data", "supported": true}]'
        return '["rev_fixture"]'

    credentials = restore.Credentials("drill-owner-fixture", "drill-runtime-fixture")
    target = SimpleNamespace(job=job, sql=query, resume_autovacuum=lambda: None)
    return restore.verify_core(target, ["rev_fixture"], credentials)


def test_drill_verification_completes_for_a_respelled_record(cli_database):
    _seed(cli_database, _record({"nested": [0.0]}, {"nested": [-0.0]}))
    _drill()


def test_drill_verification_still_fails_on_a_changed_record(cli_database):
    _seed(cli_database, _record({"nested": [1]}, {"nested": [2]}))
    with pytest.raises(RecoveryError) as raised:
        _drill()
    assert raised.value.reason == "verify_failed"


GARMIN_COUNTED = EMPTY_FAMILIES[0] + ", cannot be reproduced / yeniden üretilemez {}"


def _output(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode()


# Google's records over the bound (not tried) beside Garmin's that cannot be reproduced: each
# count with its own note, in the order verify prints them.
VERIFY_MIXED = _output(
    SUMMARY.format(0, 0),
    _google(0, 0, 2),
    GARMIN_COUNTED.format(3),
    *EMPTY_FAMILIES[1:],
    NOTE,
    UNTRIED_NOTE,
)


# The restore drill keeps its record and exit code; it only prints the count it read from
# `healthos verify` (a nonzero count, or that the count is unknown).
VERIFY_ZERO = _output(SUMMARY.format(3, 0))
VERIFY_COUNTED = _output(SUMMARY.format(1, 0), _google(1, 0, 2), *EMPTY_FAMILIES, UNTRIED_NOTE)
VERIFY_GARMIN = _output(SUMMARY.format(0, 0), GARMIN_COUNTED.format(3), *EMPTY_FAMILIES[1:], NOTE)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        pytest.param(VERIFY_ZERO, 0, id="none"),
        pytest.param(VERIFY_COUNTED, 2, id="counted"),
        pytest.param(VERIFY_GARMIN, 3, id="garmin-counted"),
        pytest.param(
            _output(SUMMARY.format(0, 0), _google(0, 0, 0, respelled=4), *EMPTY_FAMILIES),
            0,
            id="respelled-only",
        ),
        pytest.param(
            _output(
                SUMMARY.format(0, 0), _google(0, 0, 2, respelled=4), *EMPTY_FAMILIES, UNTRIED_NOTE
            ),
            2,
            id="respelled-and-counted",
        ),
        pytest.param(
            VERIFY_COUNTED.replace(
                "sayı 2".encode(), "sayı 2, verified after respelling / x".encode()
            ),
            None,
            id="garbled-respelled",
        ),
        pytest.param(
            _output(
                SUMMARY.format(0, 0),
                _google(0, 0, 2),
                GARMIN_COUNTED.format(5),
                *EMPTY_FAMILIES[1:],
                NOTE,
                UNTRIED_NOTE,
            ),
            7,
            id="summed",
        ),
        pytest.param(VERIFY_MIXED, 5, id="mixed-providers"),
        # A provider line cut short: its count is unknown, never a partial sum.
        pytest.param(
            _output(
                SUMMARY.format(0, 0),
                _google(0, 0, 2),
                EMPTY_FAMILIES[0] + ", cannot be reproduced / ",
                *EMPTY_FAMILIES[1:],
                UNTRIED_NOTE,
            ),
            None,
            id="truncated-provider-count",
        ),
        pytest.param(
            VERIFY_COUNTED.replace(f", {UNTRIED} 2".encode(), b", not tried"),
            None,
            id="truncated-untried-count",
        ),
        pytest.param(
            _output(
                SUMMARY.format(0, 0),
                _google(0, 0, 2),
                EMPTY_FAMILIES[0],
                EMPTY_FAMILIES[1].split(", mismatches")[0],
                EMPTY_FAMILIES[2],
                UNTRIED_NOTE,
            ),
            None,
            id="truncated-zero-count-line",
        ),
        pytest.param(
            VERIFY_COUNTED.replace(
                b"\n" + UNTRIED_NOTE.encode(), b"\nGarmin: checked\n" + UNTRIED_NOTE.encode()
            ),
            None,
            id="unknown-line",
        ),
        # The review's case: a provider name replaced by the note's opening words.
        pytest.param(
            VERIFY_MIXED.replace(b"Garmin:", NOTE[:56].encode() + b":"), None, id="note-as-family"
        ),
        pytest.param(VERIFY_MIXED.replace(b"Garmin:", b"Polar:"), None, id="unknown-family"),
        pytest.param(VERIFY_MIXED.replace(b"Apple:", b"Garmin:"), None, id="repeated-family"),
        pytest.param(
            VERIFY_MIXED.replace("üretilemez 3".encode(), ("üretilemez " + "9" * 4301).encode()),
            None,
            id="overlong-count",
        ),
        pytest.param(
            VERIFY_MIXED.replace("sayı 2".encode(), ("sayı " + "9" * 19).encode()),
            None,
            id="overlong-untried-count",
        ),
        pytest.param(VERIFY_MIXED.replace(NOTE.encode(), NOTE[:-1].encode()), None, id="cut-note"),
        pytest.param(
            VERIFY_MIXED.replace(UNTRIED_NOTE.encode(), UNTRIED_NOTE[:-1].encode()),
            None,
            id="cut-untried-note",
        ),
        pytest.param(VERIFY_MIXED + NOTE.encode() + b"\n", None, id="repeated-note"),
        pytest.param(
            VERIFY_MIXED + UNTRIED_NOTE.encode() + b"\n", None, id="repeated-untried-note"
        ),
        pytest.param(
            VERIFY_MIXED.replace(
                (NOTE + "\n" + UNTRIED_NOTE).encode(), (UNTRIED_NOTE + "\n" + NOTE).encode()
            ),
            None,
            id="notes-swapped",
        ),
        # Each count needs its own note: the other one does not stand in for it.
        pytest.param(
            VERIFY_COUNTED.replace(UNTRIED_NOTE.encode(), NOTE.encode()),
            None,
            id="note-for-untried",
        ),
        pytest.param(
            VERIFY_GARMIN.replace(NOTE.encode(), UNTRIED_NOTE.encode()), None, id="note-for-garmin"
        ),
        # "not tried" only ever follows Google's numbers: on another provider line it is unknown.
        pytest.param(
            VERIFY_MIXED.replace(
                EMPTY_FAMILIES[2].encode(), (EMPTY_FAMILIES[2] + f", {UNTRIED} 4").encode()
            ),
            None,
            id="untried-on-plugin-line",
        ),
        pytest.param(
            VERIFY_GARMIN.replace(
                GARMIN_COUNTED.format(3).encode(), (EMPTY_FAMILIES[0] + f", {UNTRIED} 3").encode()
            ).replace(NOTE.encode(), UNTRIED_NOTE.encode()),
            None,
            id="untried-on-garmin-line",
        ),
        # An earlier image printed one field for Google and this one prints the other: a line
        # with both was written by neither, so its two counts are not added.
        pytest.param(
            _output(
                SUMMARY.format(0, 0),
                _google(0, 0, 2).replace(
                    f", {UNTRIED} 2", f", cannot be reproduced / yeniden üretilemez 2, {UNTRIED} 2"
                ),
                *EMPTY_FAMILIES,
                NOTE,
                UNTRIED_NOTE,
            ),
            None,
            id="both-google-fields",
        ),
        # An earlier image printed Google's over-bound records under the old field: still read.
        pytest.param(
            _output(
                SUMMARY.format(0, 0),
                _google(0, 0, 0) + ", cannot be reproduced / yeniden üretilemez 2",
                *EMPTY_FAMILIES,
                NOTE,
            ),
            2,
            id="old-google-field",
        ),
        # The review's round-3 cases: every summary field, every listed family, the note last.
        pytest.param(
            VERIFY_MIXED.replace(b"0 earlier versions", b"1" * 19 + b" earlier versions"),
            None,
            id="overlong-summary-count",
        ),
        pytest.param(b"Verified 1 raw records, \n", None, id="cut-summary"),
        pytest.param(
            b"\n".join(
                line for line in VERIFY_MIXED.split(b"\n") if not line.startswith(b"Garmin")
            ),
            None,
            id="missing-family",
        ),
        pytest.param(
            VERIFY_MIXED.replace((NOTE + "\n").encode(), b"").replace(
                b"Apple:", NOTE.encode() + b"\nApple:"
            ),
            None,
            id="note-not-last",
        ),
        pytest.param(
            VERIFY_COUNTED.replace(b"Google:", b"Google-moved:"), None, id="renamed-google"
        ),
        pytest.param(b"", None, id="empty"),
        pytest.param(b"\xff\xfe not text", None, id="not-utf8"),
        pytest.param(b"Traceback (most recent call last):\n", None, id="not-verify"),
        pytest.param(VERIFY_ZERO + NOTE.encode() + b"\n", None, id="note-without-count"),
        pytest.param(
            VERIFY_ZERO + UNTRIED_NOTE.encode() + b"\n", None, id="untried-note-without-count"
        ),
        pytest.param(
            VERIFY_COUNTED.replace(b"\n" + UNTRIED_NOTE.encode(), b""),
            None,
            id="count-without-note",
        ),
        pytest.param(
            VERIFY_COUNTED.replace("sayı 2".encode(), "sayı x".encode()),
            None,
            id="garbled-count",
        ),
    ],
)
def test_drill_reads_the_count_from_verify_output(output, expected):
    assert restore.unreproducible_count(output) == expected


def test_drill_reads_the_count_from_the_real_command(cli_database):
    _seed(
        cli_database,
        _too_many(),
        _too_many(google_id="synthetic-second"),
        _record({"nested": [0.0]}, {"nested": [-0.0]}, "synthetic-respelled"),
    )
    output = CliRunner().invoke(cli.app, ["verify"]).stdout.encode()
    assert restore.unreproducible_count(output) == 2


def test_drill_reads_a_mixed_google_and_garmin_count_from_the_real_command(cli_database):
    # Google's over-bound record (not tried) beside a Garmin record set apart by the round-1
    # rule (a float zero beside a changed value): both labels, both notes, one summed count.
    from app.models.garmin import GarminRawRecord

    garmin = GarminRawRecord(
        kind="synthetic",
        key="synthetic-garmin",
        body={"nested": [0.0, 61]},
        first_seen_at=STAMP,
        body_sha256=payload_hash({"nested": [-0.0, 60]}),
    )
    _seed(cli_database, _too_many(), garmin)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        SUMMARY.format(0, 0),
        _google(0, 0, 1),
        EMPTY_FAMILIES[0] + ", cannot be reproduced / yeniden üretilemez 1",
        *EMPTY_FAMILIES[1:],
        NOTE,
        UNTRIED_NOTE,
    ]
    assert restore.unreproducible_count(result.stdout.encode()) == 2
    assert _drill() == 2


@pytest.mark.parametrize(("untried", "count"), [(False, 0), (True, 1)], ids=["proven", "untried"])
def test_verify_core_returns_what_the_verify_job_printed(cli_database, untried, count):
    rows = [_record({"nested": [0.0]}, {"nested": [-0.0]})]
    _seed(cli_database, *rows, *([_too_many(google_id="synthetic-untried")] if untried else []))
    assert _drill() == count


def test_respelling_serializes_a_record_once(monkeypatch):
    import json

    from app.services.archive.provider_verification import FamilyChecks
    from app.services.archive.raw_history_verification import judge_payload

    stored = {"samples": [0.0] * 8 + [index + 0.5 for index in range(1, 501)]}
    written = {"samples": [-0.0] * 8 + [index + 0.5 for index in range(1, 501)]}
    calls = []
    original = json.dumps

    def counted(value, *args, **kwargs):
        if isinstance(value, dict | list):
            calls.append(type(value))
        return original(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counted)
    checks = FamilyChecks("Google")
    text, expected = original(stored), payload_hash(written)
    calls.clear()
    # The last of the 255 alternatives is the writer's: one serialization, then rehashing.
    assert judge_payload(text, expected, checks, True) is None
    assert checks.respelled == 1
    assert len(calls) <= 2


# Text an earlier writer stored that this version refuses, against proven corruption. Before
# PostgreSQL's jsonb (migration 20261020_0010), the SQLite writer stored a string holding U+0000;
# jsonb cannot hold it, so only a SQLite archive of that time has one.
HISTORICAL = heart_rate(72) | {"note": "synthetic\u0000value"}


def _historical(written: dict, google_id: str = GOOGLE_ID) -> RawHealthData:
    record = _record(None, written, google_id)
    record.raw_json = literal(json.dumps(HISTORICAL), Text)
    return record


def test_historical_text_is_told_apart_from_corruption(cli_database):
    _seed(
        cli_database,
        _historical(HISTORICAL),
        _historical(heart_rate(73) | {"note": "synthetic\u0000value"}, "synthetic-changed"),
    )
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert sorted(result.stderr.splitlines()) == [
        "payload hash mismatch: synthetic/synthetic-changed",
        f"payload holds historical text this version refuses (U+0000): synthetic/{GOOGLE_ID}",
    ]
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 2, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 1, unsupported historical text / desteklenmeyen eski metin 1"
    )
    assert "synthetic\\u0000value" not in result.output


DEEP = 9_983


def test_nesting_past_the_readers_limit_is_reported_as_such(cli_database):
    deep = "[" * DEEP + "1.5" + "]" * DEEP
    record = _record(None, {"nested": [1]})
    record.raw_json = literal('{"nested": ' + deep + "}", Text)
    _seed(cli_database, record)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stderr.splitlines() == [
        f"payload nests deeper than this reader's limit: synthetic/{GOOGLE_ID}"
    ]
    assert _google_line(result.stdout) == (
        "Google: checked / denetlenen 1, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0, reader limit / okuyucu sınırı 1"
    )


def test_invalid_utf8_in_stored_text_is_a_mismatch(cli_database):
    from sqlalchemy import literal_column

    record = _record(None, {"nested": [1]})
    # Byte FF inside a quoted value: no UTF-8 text at all.
    record.raw_json = literal_column("CAST(X'7b226e6f7465223a2241ff227d' AS TEXT)")
    _seed(cli_database, record)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert result.stderr.splitlines() == [f"payload hash mismatch: synthetic/{GOOGLE_ID}"]


@pytest.mark.parametrize("column", ["google_data_point_id", "data_type"])
def test_invalid_utf8_in_metadata_still_fails_the_command(cli_database, column):
    # Only retained bodies are read as bytes and judged per row; any other column keeps the
    # driver's strict decoding, so an unreadable name never passes as verified.
    from sqlalchemy import literal_column

    record = _record({"n": 1}, {"n": 1})
    setattr(record, column, literal_column("CAST(X'41ff42' AS TEXT)"))
    _seed(cli_database, record)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    assert "Verified 1 raw records" not in result.output


def _google_line(stdout: str) -> str:
    return next(line for line in stdout.splitlines() if line.startswith("Google: "))
