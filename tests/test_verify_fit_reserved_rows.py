"""`healthos verify` counts rows stored under a FIT-reserved name without the FIT body shape.

A name once configured as an extra data type (refused since) is one possible cause, not the only
one: the note claims no origin and decides nothing about evidence. The count is a read-only
diagnosis on stderr: no row id, no value, no other configured name, and the exit code and stdout
stay what they were.
"""

import asyncio
from datetime import UTC, datetime

import pytest
from cli_records import cli_database as cli_database
from fit_factory import activity
from typer.testing import CliRunner

from app.cli import main as cli
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE, fit_body_shaped
from app.core.normalization import payload_hash
from app.models.state import RawHealthData
from app.services.providers.fit_records import parse_fit

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
PARSED = parse_fit(activity())
EXERCISE = PARSED.records[FIT_EXERCISE][0]
HEART = PARSED.records[FIT_HEART_RATE][0]
# What a Google-style extra type would have stored under the same name.
NOT_FIT = {"dataSource": {"platform": "GOOGLE"}, "value": {"synthetic": 61.5}}
SECRET = "synthetic-private-marker"


def _row(data_type: str, body: object, idx: int, digest: object = None) -> RawHealthData:
    return RawHealthData(
        google_data_point_id=f"{SECRET}-{idx}",
        data_type=data_type,
        raw_json=body,
        payload_hash=payload_hash(body if digest is None else digest),
        first_seen_at=STAMP,
        last_seen_at=STAMP,
    )


def _seed(sessions, rows) -> None:
    async def seed():
        async with sessions.begin() as session:
            session.add_all(rows)

    asyncio.run(seed())


def _verify():
    return CliRunner().invoke(cli.app, ["verify"])


def test_the_fit_writers_bodies_are_shaped():
    assert fit_body_shaped(FIT_FILE.name, PARSED.file)
    for spec in (FIT_EXERCISE, FIT_HEART_RATE):
        for record in PARSED.records[spec]:
            assert fit_body_shaped(spec.name, record)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        pytest.param(FIT_FILE.name, NOT_FIT, id="file-without-file"),
        pytest.param(FIT_FILE.name, [PARSED.file], id="file-not-an-object"),
        pytest.param(
            FIT_FILE.name,
            {FIT_FILE.json_key: {**PARSED.file[FIT_FILE.json_key], "sha256": "SYNTHETIC"}},
            id="file-digest-not-hex",
        ),
        pytest.param(
            FIT_FILE.name,
            {FIT_FILE.json_key: {**PARSED.file[FIT_FILE.json_key], "encoding": "hex"}},
            id="file-other-encoding",
        ),
        pytest.param(FIT_EXERCISE.name, NOT_FIT, id="exercise-without-record"),
        pytest.param(
            FIT_EXERCISE.name, {**EXERCISE, "dataSource": {"platform": "GOOGLE"}}, id="google"
        ),
        pytest.param(
            FIT_EXERCISE.name, {**EXERCISE, "dataSource": {"platform": ["FIT"]}}, id="list-platform"
        ),
        pytest.param(FIT_HEART_RATE.name, EXERCISE, id="heart-rate-holding-an-exercise"),
        # Lookalikes: the right outer key and platform around an empty or partial record.
        pytest.param(
            FIT_HEART_RATE.name,
            {"dataSource": {"platform": "GARMIN"}, FIT_HEART_RATE.json_key: {}},
            id="empty-heart-rate",
        ),
        pytest.param(
            FIT_EXERCISE.name,
            {"dataSource": {"platform": "FIT"}, FIT_EXERCISE.json_key: {}},
            id="empty-exercise",
        ),
        pytest.param(
            FIT_HEART_RATE.name,
            {
                **HEART,
                FIT_HEART_RATE.json_key: {**HEART[FIT_HEART_RATE.json_key], "beatsPerMinute": True},
            },
            id="boolean-beats",
        ),
        pytest.param(
            FIT_EXERCISE.name,
            {**EXERCISE, FIT_EXERCISE.json_key: {"interval": {}}},
            id="exercise-without-type",
        ),
        pytest.param("garmin-fit", PARSED.file, id="namespace-itself"),
        pytest.param("garmin-fit-synthetic", EXERCISE, id="other-name"),
    ],
)
def test_bodies_without_the_fit_shape(name, body):
    assert not fit_body_shaped(name, body)


def test_verify_counts_reserved_rows_without_a_fit_body(cli_database):
    rows = [
        # FIT import's own rows, and ordinary types: never counted.
        _row(FIT_FILE.name, PARSED.file, 0),
        _row(FIT_EXERCISE.name, EXERCISE, 1),
        _row(FIT_HEART_RATE.name, HEART, 2),
        _row("heart-rate", NOT_FIT, 3),
        _row("garmin-fitness", NOT_FIT, 4),
        # Without the structure FIT import writes (for example stored under a configured extra).
        _row(FIT_EXERCISE.name, NOT_FIT, 5),
        _row(FIT_HEART_RATE.name, NOT_FIT, 6),
        _row(FIT_HEART_RATE.name, {**NOT_FIT, "n": 1}, 7),
        _row("garmin-fit-synthetic", EXERCISE, 8),
        _row("garmin-fit", NOT_FIT, 9),
    ]
    _seed(cli_database, rows)
    result = _verify()
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "Verified 10 raw records, 0 earlier versions, 0 stored Google responses and 0 identity "
        "aliases\n"
    )
    assert result.stderr.splitlines() == [
        "note: raw records under the FIT-reserved type garmin-fit-exercise without the expected "
        "FIT structure: 1; they remain unchanged in the archive / FIT'e ayrılmış "
        "garmin-fit-exercise türünde beklenen FIT yapısı olmadan saklanmış ham kayıt: 1; arşivde "
        "değişmeden kalırlar",
        "note: raw records under the FIT-reserved type garmin-fit-heart-rate without the expected "
        "FIT structure: 2; they remain unchanged in the archive / FIT'e ayrılmış "
        "garmin-fit-heart-rate türünde beklenen FIT yapısı olmadan saklanmış ham kayıt: 2; arşivde "
        "değişmeden kalırlar",
        "note: raw records under another name of the FIT namespace (garmin-fit, garmin-fit-*) "
        "without the expected FIT structure: 2; they remain unchanged in the archive / FIT ad "
        "alanının başka bir adı altında (garmin-fit, garmin-fit-*) beklenen FIT yapısı olmadan "
        "saklanmış ham kayıt: 2; arşivde değişmeden kalırlar",
    ]
    # Counts only: no row id, no configured name outside the fixed ones, no value.
    for private in (SECRET, "garmin-fit-synthetic", "61.5", "synthetic"):
        assert private not in result.output


FILE_NOTE = (
    "note: raw records under the FIT-reserved type garmin-fit-file without the expected FIT "
    "structure: 1; they remain unchanged in the archive / FIT'e ayrılmış garmin-fit-file türünde "
    "beklenen FIT yapısı olmadan saklanmış ham kayıt: 1; arşivde değişmeden kalırlar"
)
# A genuine upload whose envelope lost only its encoding field: bytes and inner digest intact.
NO_ENCODING = {
    **PARSED.file,
    FIT_FILE.json_key: {
        key: value for key, value in PARSED.file[FIT_FILE.json_key].items() if key != "encoding"
    },
}


@pytest.mark.parametrize(
    ("body", "counted"),
    [
        pytest.param(PARSED.file, False, id="writer-control"),
        pytest.param(NO_ENCODING, True, id="missing-encoding"),
        pytest.param(NOT_FIT, True, id="no-file-object"),
    ],
)
def test_a_reserved_file_row_without_the_structure_is_counted(cli_database, body, counted):
    # The note states only the missing structure: no claim about where the row came from, and no
    # claim about whether it is evidence (that is the evidence checks' question).
    _seed(cli_database, [_row(FIT_FILE.name, body, 0)])
    result = _verify()
    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines() == ([FILE_NOTE] if counted else [])
    for claim in ("EXTRA_DATA_TYPES", "configured", "evidence", "kanıt"):
        assert claim not in result.stderr


@pytest.mark.parametrize("name", [FIT_EXERCISE.name, "garmin-fit-trial"])
def test_a_changed_reserved_row_stays_an_error_and_is_still_counted(cli_database, name):
    # The diagnosis never replaces the digest check: a changed body still fails the command, with
    # verify's existing mismatch line (unchanged local output, which names the record). Only the
    # new note promises fixed names and counts.
    _seed(cli_database, [_row(name, NOT_FIT, 0, digest={"changed": True})])
    result = _verify()
    assert result.exit_code == 1, result.output
    lines = result.stderr.splitlines()
    assert any(line.startswith("payload hash mismatch: ") for line in lines)
    (note,) = [line for line in lines if line.startswith("note: raw records under ")]
    assert ": 1;" in note
    assert SECRET not in note
    assert "garmin-fit-trial" not in note


def test_no_note_without_such_rows(cli_database):
    _seed(cli_database, [_row(FIT_FILE.name, PARSED.file, 0), _row("heart-rate", NOT_FIT, 1)])
    result = _verify()
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
