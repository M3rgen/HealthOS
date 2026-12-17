"""The package verifier reads retained stored text the one strict way, inline and streamed.

A record's retained digest covers the value its writer stored. Text no writer could have
produced (a repeated member, an unpaired surrogate, U+0000, a number that only rounds to the
writer's double) is refused as `source` before it is hashed, at any body size. jsonb's own
respellings of a writer's `-0.0` or `1e+16` pass only when a bounded writer alternative
reproduces the digest. All values are invented.
"""

from uuid import UUID

import pytest
from test_package_verify import OWNER_ID, package, project

from app.apple.records import body_digest
from app.core.normalization import payload_hash
from app.services.archive.package import encode
from app.services.archive.plugin_adoption import content_hash
from scripts import verify_package as verifier

TABLES = {
    "apple_raw_records": ("body", "body_sha256", body_digest),
    "garmin_raw_records": ("body", "body_sha256", payload_hash),
    "plugin_records": ("body", "content_hash", content_hash),
    "raw_health_data": ("raw_json", "payload_hash", payload_hash),
    "raw_health_data_versions": ("raw_json", "payload_hash", payload_hash),
    "webhook_notifications": ("raw_json", "element_hash", payload_hash),
}
# Past the verifier's inline block, so the body is canonicalized as a stream.
PAD = 70_000
OWNER = {
    "plugin_id": OWNER_ID,
    "version": None,
    "archive_sha256": None,
    "manifest_sha256": None,
}


async def _verify(tmp_path, name, stored: str, written: object, *, pad: bool):
    column, digest_column, digest = TABLES[name]
    if pad:
        written = {"a": "p" * PAD} | written
        stored = '{"a": "' + "p" * PAD + '", ' + stored.lstrip()[1:]
    row = project(
        name,
        **{
            column: encode.JsonText(stored.encode()),
            digest_column: digest(written),
            "plugin_id": OWNER_ID,
            "raw_id": UUID(int=1),
        },
    )
    rows = {name: [row]}
    if name == "raw_health_data_versions":
        rows["raw_health_data"] = [
            project(
                "raw_health_data", raw_json=encode.JsonText(b"{}"), payload_hash=payload_hash({})
            )
        ]
    archive = tmp_path / "retained.zip"
    await package(archive, rows, auxiliary={verifier.OWNER: [OWNER]})
    try:
        return verifier.verify_package(archive)
    except verifier.VerificationError as error:
        return error.code


# Outside every writer's output: each is refused before hashing.
NOT_WRITTEN = {
    # The review's case: the escaped second key is the same name; json keeps the last value.
    "repeated-escaped-member": ('{"x": 18, "\\u0078": 1.5}', {"x": 1.5}),
    # The stream's key index kept only the last of two equal keys.
    "repeated-inexact-first": ('{"x": 1.50000000000000001, "x": 1.5}', {"x": 1.5}),
    "unpaired-surrogate-value": ('{"x": ["\\ud800", 0.0]}', {"x": [1, 0.0]}),
    "unpaired-surrogate-key": ('{"\\udc00": 1}', {"y": 1}),
    "nul": ('{"x": "a\\u0000"}', {"x": "a\u0000"}),
}


@pytest.mark.parametrize("pad", [False, True], ids=["inline", "streamed"])
@pytest.mark.parametrize("case", sorted(NOT_WRITTEN))
@pytest.mark.parametrize("name", sorted(TABLES))
async def test_text_no_writer_produced_is_refused(tmp_path, name, case, pad):
    stored, written = NOT_WRITTEN[case]
    assert await _verify(tmp_path, name, stored, written, pad=pad) == "source"


async def test_valid_surrogate_pair_is_a_writers_text(tmp_path):
    for pad in (False, True):
        result = await _verify(
            tmp_path, "raw_health_data", '{"x": "\\ud83d\\ude00"}', {"x": "😀"}, pad=pad
        )
        assert result.totals.rows == 1


# jsonb's respellings of the writer's numbers, in the tables stored as jsonb.
RESPELLED = {
    "negative-zero": ('{"x": 0.0, "y": 1}', {"x": -0.0, "y": 1}),
    "exponent": ('{"x": 10000000000000000}', {"x": 1e16}),
}
JSONB_RECORDS = [
    "apple_raw_records",
    "garmin_raw_records",
    "raw_health_data",
    "raw_health_data_versions",
]


@pytest.mark.parametrize("pad", [False, True], ids=["inline", "streamed"])
@pytest.mark.parametrize("case", sorted(RESPELLED))
@pytest.mark.parametrize("name", JSONB_RECORDS)
async def test_jsonb_respelling_verifies_only_with_a_matching_digest(tmp_path, name, case, pad):
    stored, written = RESPELLED[case]
    result = await _verify(tmp_path, name, stored, written, pad=pad)
    assert not isinstance(result, str), result
    assert result.totals.respelled == 1
    # A value changed beside the respelled number reproduces no digest.
    changed = stored.replace("}", ', "z": 2}', 1)
    assert await _verify(tmp_path, name, changed, written | {"z": 1}, pad=pad) == "source"


@pytest.mark.parametrize("name", ["plugin_records", "webhook_notifications"])
async def test_text_kept_as_written_is_not_respelled(tmp_path, name):
    stored, written = RESPELLED["negative-zero"]
    assert await _verify(tmp_path, name, stored, written, pad=False) == "source"


async def test_respelling_is_bounded(tmp_path):
    # More candidate numbers than the bound: nothing is tried and the digest must match.
    written = {"zeros": [-0.0] * (verifier.RESPELLING_POSITIONS + 1)}
    stored = '{"zeros": [' + ", ".join(["0.0"] * (verifier.RESPELLING_POSITIONS + 1)) + "]}"
    assert await _verify(tmp_path, "raw_health_data", stored, written, pad=False) == "source"


async def test_writer_text_verifies_without_a_respelling_count(tmp_path):
    result = await _verify(
        tmp_path, "raw_health_data", '{"x": -0.0, "y": 1.5}', {"x": -0.0, "y": 1.5}, pad=True
    )
    assert result.totals.rows == 1 and result.totals.respelled == 0


# The review's shape: eight float zeros then 1.5 through 9800.5, about 67 kB (streamed). The
# writer had -0.0 at all eight, so only the last of the 255 alternatives reproduces the digest.
SAMPLES_STORED = {"samples": [0.0] * 8 + [index + 0.5 for index in range(1, 9801)]}
SAMPLES_WRITTEN = {"samples": [-0.0] * 8 + [index + 0.5 for index in range(1, 9801)]}


def _counting(monkeypatch, module, name):
    calls = []
    original = getattr(module, name)

    def counted(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


def _container_dumps(monkeypatch):
    import json

    calls = []
    original = json.dumps

    def counted(value, *args, **kwargs):
        if isinstance(value, dict | list):
            calls.append(type(value))
        return original(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counted)
    return calls


def _match(tmp_path, text: str, expected: str):
    import io
    import tempfile
    from contextlib import closing
    from pathlib import Path

    raw = text.encode()
    directory = Path(tempfile.mkdtemp(dir=tmp_path))
    row = verifier.JsonRow(io.BytesIO(raw), len(raw), directory)
    with closing(verifier._index(directory, 1 << 30)) as db:
        return verifier.retained_match(row, verifier.Span(0, len(raw)), db, expected, respells=True)


def test_streamed_respelling_canonicalizes_the_body_once(tmp_path, monkeypatch):
    import json

    text = json.dumps(SAMPLES_STORED, separators=(",", ":"))
    assert len(text) > verifier.BLOCK
    passes = _counting(monkeypatch, verifier, "_canonical")
    assert _match(tmp_path, text, payload_hash(SAMPLES_WRITTEN)) is True
    # One parse, sort and canonicalization; the alternatives rehash its spooled bytes.
    assert len(passes) == 1


def test_inline_respelling_serializes_the_body_once(tmp_path, monkeypatch):
    import json

    stored = {"samples": SAMPLES_STORED["samples"][:500]}
    written = {"samples": SAMPLES_WRITTEN["samples"][:500]}
    text, expected = json.dumps(stored, separators=(",", ":")), payload_hash(written)
    assert len(text) <= verifier.BLOCK
    containers = _container_dumps(monkeypatch)
    assert _match(tmp_path, text, expected) is True
    # The direct digest and one serialization split at the candidates; never one per choice.
    assert len(containers) <= 2
