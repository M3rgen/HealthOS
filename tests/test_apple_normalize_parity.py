"""Compare the 13 P20 synthetic cases to rows frozen from the released core writer."""

import hashlib
import io
import json
import zipfile
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import apple_fixtures as fx
import pytest

from app.apple.hae import parse_hae
from app.apple.upload import ExportUpload
from app.services.providers.apple_normalize import build_rows

PIN = "a1ecda0ac932c09efc9fe6ef221a56d14f3e1ffe"
SNAPSHOT = Path(__file__).with_name("fixtures") / "apple-normalize-a1ecda0a.json"


def _corpus():
    variants = [
        ("StepCount", "17", "count"),
        ("DistanceWalkingRunning", "1.5", "mi"),
        ("ActiveEnergyBurned", "418.4", "kJ"),
        ("BasalEnergyBurned", "17.2", "kcal"),
        ("HeartRate", "65", "count/min"),
        ("RestingHeartRate", "56", "count/min"),
        ("OxygenSaturation", "0.97", "%"),
        ("RespiratoryRate", "14.5", "count/min"),
        ("VO2Max", "44.1", "mL/min·kg"),
        ("BodyMass", "176.37", "lb"),
        ("BodyTemperature", "98.6", "degF"),
        ("SyntheticUnknown", "3.5", "u"),
    ]
    xml = fx.export_xml(
        *(
            fx.record("HKQuantityTypeIdentifier" + name, value, unit=unit)
            for name, value, unit in variants
        ),
        fx.hrv_record(),
        fx.sleep_record(),
        fx.workout(),
        fx.blood_pressure(),
        fx.activity_summary(),
        fx.element("SyntheticUnknown", {"source": "example"}),
    )
    phone = fx.hae_body(metrics=[fx.hae_steps(), fx.hae_heart_rate()])
    return {
        "export.xml": xml,
        "localized.zip": fx.export_zip(xml, name="exportacije/izvoz.xml", streaming=True),
        "phone.json": phone,
        "phone-duplicate.json": phone,
        "phone-correction.json": fx.hae_body(metrics=[fx.hae_steps(2345), fx.hae_heart_rate()]),
        "v1.json": fx.hae_body(metrics=[fx.hae_sleep_summary()], workouts=[fx.hae_workout_v1()]),
        "v2.json": fx.hae_body(
            metrics=[fx.hae_sleep_stages(), fx.hae_blood_pressure()],
            workouts=[fx.hae_workout_v2()],
        ),
        "skips.json": fx.hae_body(metrics=[None, {}, fx.hae_steps()], symptoms=[{}]),
        "bad-object.json": b"[]",
        "bad-json.json": b'{"data":',
        "duplicate-key.json": b'{"data":{},"data":{}}',
        "nonfinite.json": b'{"data":{"metrics":[NaN]}}',
        "truncated.xml": xml[:-19],
    }


def _canonical(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (Decimal, float, int)) and not isinstance(value, bool):
        return format(Decimal(str(value)).normalize(), "f")
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items() if v is not None}
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    return value


def _input_fingerprint(name, data):
    if not name.endswith(".zip"):
        return {"wire_sha256": hashlib.sha256(data).hexdigest()}
    # ZIP wrapper timestamps and deflate output can vary. Pin the ordered members,
    # uncompressed bytes and the flags and method needed to exercise streaming deflate.
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {
            "zip_members": [
                {
                    "name": member.filename,
                    "flags": member.flag_bits,
                    "compression": member.compress_type,
                    "sha256": hashlib.sha256(archive.read(member)).hexdigest(),
                }
                for member in archive.infolist()
            ]
        }


def _parse(name, data):
    if name.endswith(".json"):
        parsed = parse_hae(data)
        return parsed.records, {
            "counts": parsed.counts,
            "skipped": parsed.skipped,
            "invalid": parsed.invalid,
        }
    reader = ExportUpload()
    records = []
    for chunk in fx.chunked(data, 71):
        records.extend(reader.feed(chunk))
    records.extend(reader.close())
    return records, {"counts": reader.counts, "skipped": reader.skipped}


def _convert_record(record):
    tables, skipped = build_rows([record])
    return {
        "raw": json.loads(json.dumps(asdict(record), default=datetime.isoformat, allow_nan=False)),
        "skipped": skipped,
        "rows": [
            [model.__tablename__, _canonical(fields)]
            for model, values in tables.items()
            for fields in values
        ],
    }


CASES = _corpus()


@pytest.fixture(scope="module")
def baseline():
    data = json.loads(SNAPSHOT.read_text())
    assert data["reference"] == PIN
    scenarios = data["scenarios"]
    for case in scenarios.values():
        for record in case.get("records", []):
            raw = record["raw"]
            raw["key"] = raw.pop("record_identity")
    return scenarios


@pytest.mark.parametrize("name", CASES)
def test_released_apple_scenario(name, baseline):
    data = CASES[name]
    actual = _input_fingerprint(name, data)
    expected = baseline[name]
    if "rejection" in expected:
        with pytest.raises(ValueError) as error:
            _parse(name, data)
        actual["rejection"] = str(error.value)
    else:
        records, counters = _parse(name, data)
        actual.update(counters, records=[_convert_record(record) for record in records])
    assert actual == expected


def test_frozen_corpus_covers_all_14_tables_and_raw_versions(baseline):
    assert set(CASES) == baseline.keys() and len(baseline) == 13
    tables = [
        table
        for case in baseline.values()
        for record in case.get("records", [])
        for table, _ in record["rows"]
    ]
    assert len(tables) == 65 and len(set(tables)) == 14
    assert baseline["export.xml"]["records"] == baseline["localized.zip"]["records"]
    phone, repeated, corrected = [
        baseline[name]["records"]
        for name in ("phone.json", "phone-duplicate.json", "phone-correction.json")
    ]
    assert phone == repeated
    assert phone[0]["raw"]["key"] == corrected[0]["raw"]["key"]
    assert phone[0]["raw"]["digest"] != corrected[0]["raw"]["digest"]
