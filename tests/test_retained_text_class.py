"""Retained stored text: the writers' output verifies, anything outside it is a mismatch.

One strict reading (scripts/verify_package.py retained_json, and the streamed canonical digest by
the same rules) serves every retained-digest check. Generated bodies, spelled as the writers and
jsonb spell them, must verify on every path; each mutation into text no writer stores must be a
mismatch on every path: never "cannot be reproduced", never an unhandled error, and the value is
never printed. All values are generated from a fixed seed and invented.

Coverage: every generated body (BODIES, each in both spellings: 80 texts) on every in-process
path, and every mutation of each. healthos verify runs on the SQLite engine, which stores text as
written, so it takes the json.dumps spelling of each body (40 texts per run); the jsonb spelling
is the package verifier's input. The jsonb spelling keeps an integral float such as 1e+16 in its
exponent form: printed as an integer it is the respelling class, which tests of its own cover
(test_package_verifier_takes_jsonb_respellings_only_with_a_match and the PostgreSQL tests).
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import random
import struct
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from cli_records import cli_database as cli_database
from sqlalchemy import Text, insert, literal
from support.plugin_adoption import BINDING
from typer.testing import CliRunner

from app.apple.records import body_digest
from app.cli import main as cli
from app.core.jsonb import NOT_A_WRITER_BODY, stored_body
from app.core.normalization import payload_hash
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugins import InstalledPlugin
from app.models.state import RawHealthData
from app.services.archive import plugin_records as records
from app.services.archive.package import encode
from app.services.archive.plugin_adoption import content_hash
from app.services.archive.plugin_payloads import PluginArchiveError
from scripts import verify_package as verifier

SEED = 20261212
BODIES = 40
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
OWNER = "synthetic-class-plugin"
CHARACTERS = 'aZ09 _-"\\/\n\t\x7fçÖğİş€😀𝄞 '


def _double(rng: random.Random) -> float:
    while True:
        value = struct.unpack("<d", rng.getrandbits(64).to_bytes(8, "little"))[0]
        if math.isfinite(value):
            return value


def _number(rng: random.Random) -> object:
    kind = rng.randrange(6)
    if kind == 0:
        return _double(rng)
    if kind == 1:
        return rng.choice([0.0, 1.5, 1e-07, 5e-324, 1.7976931348623157e308, 0.1, 100.0])
    if kind == 2:
        return rng.randrange(-(10**20), 10**20)
    if kind == 3:
        return round(rng.uniform(-1000, 1000), rng.randrange(1, 6))
    return rng.randrange(-1000, 1000)


def _text(rng: random.Random) -> str:
    return "".join(rng.choice(CHARACTERS) for _ in range(rng.randrange(0, 8)))


def _value(rng: random.Random, depth: int = 0) -> object:
    kind = rng.randrange(7 if depth < 3 else 4)
    if kind == 0:
        return _number(rng)
    if kind == 1:
        return _text(rng)
    if kind == 2:
        return rng.choice([True, False, None])
    if kind == 3:
        return _number(rng)
    if kind == 4:
        return [_value(rng, depth + 1) for _ in range(rng.randrange(0, 4))]
    return {"k" + _text(rng): _value(rng, depth + 1) for _ in range(rng.randrange(0, 4))}


def _body(rng: random.Random) -> dict:
    # Fixed members the mutations rewrite; random members around them. Every body holds a
    # float zero, which once let an unreadable Garmin or Apple body pass as not reproducible.
    body = {"k" + _text(rng): _value(rng) for _ in range(rng.randrange(1, 5))}
    return body | {"f": 1.25 + rng.randrange(1000) / 8, "nz": -0.0, "z0": 0.0, "s": _text(rng)}


def _jsonb_order(key: str) -> tuple[int, bytes]:
    data = key.encode("utf-8")
    return len(data), data


def _jsonb_number(value: float) -> str:
    plain = format(Decimal(repr(value)), "f")
    # A float jsonb would print as an integer is the respelling class, checked apart.
    return plain if "." in plain else repr(value)


def _jsonb_text(value: object) -> str:
    """A writer's body as PostgreSQL prints its jsonb: sorted keys, plain decimals, ", "."""
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda item: _jsonb_order(item[0]))
        return "{" + ", ".join(f"{_jsonb_text(k)}: {_jsonb_text(v)}" for k, v in items) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_jsonb_text(item) for item in value) + "]"
    if type(value) is float:
        return _jsonb_number(value)
    return json.dumps(value, ensure_ascii=False)


def _writer_texts(rng: random.Random) -> list[tuple[dict, str]]:
    texts = []
    for _ in range(BODIES):
        body = _body(rng)
        texts.append((body, json.dumps(body)))
        texts.append((body, _jsonb_text(body)))
    return texts


def _member(text: str, key: str, value: object) -> str:
    for spelled in (json.dumps(value), json.dumps(value, ensure_ascii=False)):
        if text.count(token := f'"{key}": {spelled}') == 1:
            return token
    raise AssertionError(key)


def _inexact(value: float) -> str:
    # The same double from a decimal with more digits: a float decoder rounds it back.
    mantissa, _, exponent = repr(value).partition("e")
    return mantissa + "0000000000000000001" + (f"e{exponent}" if exponent else "")


def _mutations(body: dict, text: str) -> dict[str, str]:
    """Texts no writer stores, each hashing as ``body`` under a lax reading where it can."""
    f = _member(text, "f", body["f"])
    nz = _member(text, "nz", -0.0)
    z0 = _member(text, "z0", 0.0)
    s = _member(text, "s", body["s"])
    return {
        "inexact-number": text.replace(f, f'"f": {_inexact(body["f"])}'),
        "tiny-for-negative-zero": text.replace(nz, '"nz": -0.' + "0" * 400 + "1"),
        "repeated-escaped-member": "{" + '"\\u0066": 0, ' + text[1:],
        "repeated-member-last": text[:-1] + ', "s": ' + json.dumps(body["s"]) + "}",
        "unpaired-surrogate": text.replace(s, '"s": "\\ud800"'),
        "unpaired-surrogate-key": "{" + '"\\udc00x": 1, ' + text[1:],
        "nul": text.replace(s, '"s": "\\u0000"'),
        "nan": text.replace(z0, '"z0": NaN'),
        "infinity": text.replace(z0, '"z0": Infinity'),
        "leading-zero": text.replace(z0, '"z0": 00.0'),
        "trailing-content": text + " 0",
    }


CASES = _writer_texts(random.Random(SEED))
MUTATIONS = sorted(_mutations(*CASES[0]))


def test_the_generated_bodies_cover_the_writer_spellings():
    texts = [text for _, text in CASES]
    assert any("😀" in text for text in texts) and any("\\ud83d" in text for text in texts)
    assert any("e-" in text for text in texts) and any("0.000000" in text for text in texts)
    for body, text in CASES:
        assert set(_mutations(body, text)) == set(MUTATIONS)


# The application's reader (healthos verify, adopted evidence, legacy replay).


def test_app_reader_reads_every_writer_text_as_its_body():
    for body, text in CASES:
        value = stored_body(text)
        assert value is not NOT_A_WRITER_BODY, text
        assert payload_hash(value) == payload_hash(body)
        assert math.copysign(1.0, value["nz"]) < 0


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_app_reader_refuses_each_mutation(mutation):
    for body, text in CASES:
        assert stored_body(_mutations(body, text)[mutation]) is NOT_A_WRITER_BODY


def _replay(text: str, digest: str):
    row = {
        "id": "record-1",
        "source_key": "k",
        "content_hash": digest,
        "body": text,
        "channel": "default",
        "source_name": None,
        "source_timezone": None,
        "device": None,
        "legacy": True,
        "start_time": None,
        "end_time": None,
        "payload_id": None,
    }
    return records.replay_record(row, BINDING, "steps")


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_legacy_replay_follows_the_same_reading(mutation):
    for body, text in CASES:
        assert _replay(text, content_hash(body))[0]["body"] == body
        with pytest.raises(PluginArchiveError, match="archive_legacy_record_integrity"):
            _replay(_mutations(body, text)[mutation], content_hash(body))


# The standalone package verifier, inline and streamed.


def _package_check(tmp_path, text: str, expected: str, *, respells: bool) -> str:
    # As the package writer embeds it: whitespace between tokens removed, nothing else.
    raw = encode._JsonCompactor().feed(text.encode("utf-8"))
    directory = Path(tempfile.mkdtemp(dir=tmp_path))
    row = verifier.JsonRow(io.BytesIO(raw), len(raw), directory)
    with closing(verifier._index(directory, 1 << 30)) as db:
        try:
            found = verifier.retained_match(
                row, verifier.Span(0, len(raw)), db, expected, respells=respells
            )
        except verifier.VerificationError as error:
            return error.code
    return "respelled" if found else "direct"


@pytest.fixture(params=["inline", "streamed"])
def package_path(request, monkeypatch):
    if request.param == "streamed":
        # A block smaller than every body: each one is canonicalized as a stream, with keys,
        # escapes and numbers split across reads.
        monkeypatch.setattr(verifier, "BLOCK", 7)
    return request.param


@pytest.mark.parametrize("respells", [False, True], ids=["json", "jsonb"])
def test_package_verifier_reads_every_writer_text_as_its_body(tmp_path, package_path, respells):
    for body, text in CASES:
        assert _package_check(tmp_path, text, payload_hash(body), respells=respells) == "direct"


# Invalid JSON: in a package the row scanner refuses it as `row` before any digest is taken.
SYNTAX = {"nan", "infinity", "leading-zero", "trailing-content"}


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_package_verifier_refuses_each_mutation(tmp_path, package_path, mutation):
    refused = {"source", "row"} if mutation in SYNTAX else {"source"}
    for body, text in CASES:
        changed = _mutations(body, text)[mutation]
        assert _package_check(tmp_path, changed, payload_hash(body), respells=True) in refused


def test_package_verifier_takes_jsonb_respellings_only_with_a_match(tmp_path, package_path):
    for body, text in CASES:
        respelled = text.replace(_member(text, "nz", -0.0), '"nz": 0.0')
        expected = payload_hash(body)
        assert _package_check(tmp_path, respelled, expected, respells=True) == "respelled"
        assert _package_check(tmp_path, respelled, expected, respells=False) == "source"


# healthos verify on the SQLite test engine: Google current rows, Garmin, Apple and plugin
# records, and adopted evidence, all in one archive per outcome.


def _seed(sessions, texts: list[tuple[dict, str]]) -> None:
    async def seed():
        async with sessions.begin() as session:
            await session.execute(
                insert(InstalledPlugin), {"id": OWNER, "registry_identity": "fixture"}
            )
            for index, (body, text) in enumerate(texts):
                stored = literal(text, Text)
                await session.execute(
                    insert(RawHealthData).values(
                        google_data_point_id=f"synthetic-class-{index}",
                        data_type="synthetic",
                        raw_json=stored,
                        payload_hash=payload_hash(body),
                        first_seen_at=STAMP,
                        last_seen_at=STAMP,
                    )
                )
                garmin = await session.scalar(
                    insert(GarminRawRecord)
                    .values(
                        kind="synthetic",
                        key=f"class-{index}",
                        body=stored,
                        first_seen_at=STAMP,
                        body_sha256=payload_hash(body),
                    )
                    .returning(GarminRawRecord.id)
                )
                await session.execute(
                    insert(AppleRawRecord).values(
                        channel="hae",
                        kind="hae-metric",
                        type="synthetic",
                        key=f"class-{index}",
                        body=stored,
                        first_seen_at=STAMP,
                        body_sha256=body_digest(body),
                    )
                )
                await session.execute(
                    insert(PluginRecord).values(
                        id=f"class-{index}",
                        plugin_id=OWNER,
                        channel="synthetic",
                        kind="synthetic",
                        source_key=f"class-{index}",
                        body=stored,
                        content_hash=content_hash(body),
                    )
                )
                session.add(
                    PluginLegacyArchive(
                        id=f"class-mapping-{index}",
                        plugin_id=OWNER,
                        evidence_type="record",
                        legacy_table="garmin_raw_records",
                        legacy_pk=str(garmin),
                        channel="synthetic",
                        kind="synthetic",
                        source_key=f"class-evidence-{index}",
                        content_hash=payload_hash(body),
                        canonical_record_id=f"legacy:class-{index}",
                        verified_count=1,
                        verified_sha256=payload_hash(body),
                    )
                )

    asyncio.run(seed())


def _family(stdout: str, family: str) -> str:
    return next(line for line in stdout.splitlines() if line.startswith(f"{family}: "))


def test_verify_checks_every_writer_text(cli_database):
    # The SQLite engine stores text as written: every body in json.dumps spelling (the jsonb
    # spelling of the same body differs only in order, whitespace and decimal form).
    texts = [(body, text) for body, text in CASES[::2]]
    _seed(cli_database, texts)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].startswith(f"Verified {len(texts)} raw records")
    count = len(texts)
    for family, checked in (("Garmin", count), ("Apple", count), ("Plugin/Eklenti", 2 * count)):
        assert _family(result.stdout, family) == (
            f"{family}: checked / denetlenen {checked}, unavailable / erişilemeyen 0, "
            "mismatches / uyuşmazlık 0"
        )


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_verify_refuses_each_mutation_on_every_path(cli_database, mutation):
    # Both spellings of every body: the SQLite engine stores either text as written.
    texts = [(body, _mutations(body, text)[mutation]) for body, text in CASES]
    _seed(cli_database, texts)
    result = CliRunner().invoke(cli.app, ["verify"])
    assert result.exit_code == 1, result.output
    google = [line for line in result.stderr.splitlines() if "payload hash mismatch" in line]
    assert len(google) == len(texts)
    count = len(texts)
    for family, mismatches in (("Garmin", count), ("Apple", count), ("Plugin/Eklenti", 2 * count)):
        assert _family(result.stdout, family) == (
            f"{family}: checked / denetlenen {mismatches}, unavailable / erişilemeyen 0, "
            f"mismatches / uyuşmazlık {mismatches}"
        )
    assert "cannot be reproduced" not in result.stdout
    assert "Traceback" not in result.output and "error_type" not in result.output
    for body, _ in texts:
        assert str(body["f"]) not in result.output


def test_one_serialization_search_agrees_with_trying_each_alternative():
    # respelled_digest_match (serialize once, rehash per choice) against the reference
    # reproduced_by_respelling (rebuild and hash per choice), on generated bodies holding up to
    # nine candidates, each written as -0.0 or 1e16 by a random choice.
    rng = random.Random(SEED + 1)
    agreed = 0
    for body, _ in CASES:
        count = rng.randrange(0, verifier.RESPELLING_POSITIONS + 2)
        stored = dict(body, extra=[0.0 if rng.random() < 0.5 else 10**16 for _ in range(count)])
        written = dict(
            stored,
            extra=[-0.0 if v == 0 else 1e16 if rng.random() < 0.7 else v for v in stored["extra"]],
        )
        for expected in (payload_hash(written), payload_hash(stored | {"other": 1})):
            reference = verifier.reproduced_by_respelling(
                stored, lambda value, expected=expected: payload_hash(value) == expected
            )
            assert verifier.respelled_digest_match(stored, expected) == reference
            agreed += 1
    assert agreed == 2 * len(CASES)
