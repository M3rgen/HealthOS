"""P07/P08 round 2: every value form a builder can put into a member id, a ``record`` or an
evidence field, and the Umay boundary's mapping of each.

Two pins. ``PRODUCERS`` lists each production site that builds such a value, read from the
source, so a new producer (and with it, possibly a new form) fails here until it is classified
in ``selection_witness.MEMBER_FORMS``/``RECORD_FORMS``. The form tests then check that each
known form maps as documented and that anything else refuses the read."""

import ast
import json
import re
from pathlib import Path
from uuid import UUID

import pytest

from app.core.archive_evidence import ArchiveEvidence
from app.services.umay.selection_witness import (
    MEMBER_FORMS,
    RECORD_FORMS,
    SelectionWitness,
    form,
)

ROOT = Path(__file__).resolve().parents[1]
# Where cached, daily and interpretation evidence is built. Archive pages (umay/archive_*)
# key their own witnesses (P10/P11/P12a) and are not selection evidence.
PRODUCER_DIRECTORIES = (
    "app/core",
    "app/services/dashboard_views",
    "app/services/interpretation",
    "app/services/providers",
    "app/services/readers",
)
VALUE_KEYWORDS = {"record", "evidence_id", "evidence_members", "x_records", "y_records"}
VALUE_CALLS = {"raw_reference", "projection_id", "reader_witness", "traced_session_id"}
VALUE_PREFIXES = ("evidence.", "reader.", "declared.", "synthetic:", "s.", "raw.", "projection.")

# Classification of every producer below (round 2 review):
# - raw_reference('garmin'|'apple'|archive|GARMIN.lower()) -> member "direct": keyed.
# - raw_reference('google') -> member "google": unchanged, Google bodies are delivered whole.
# - projection_id(...) -> member "projection": unchanged, preimage is shown normalized values.
# - selected_build record "evidence." + set digest -> record "set": keyed (review B1).
# - 'record': raw.google_data_point_id -> "google_synthetic" (parsers/common v1 'synthetic:'
#   and parsers/identity v2 'synthetic:v2s:', both hashes of the delivered Google record) or
#   "google_name"; 'record': str(row.id)/str(item.id) -> "row"; record=member/obs[...] and
#   x_/y_records re-send the forms above.
# - reader_witness / 'reader.' / 'declared.' -> plugin contract values; refused at Umay.
# - 's.' -> sleep session ids (selected_read); mapped by the session field, refused as records.
# - app/core/archive_evidence.py builds the keyed witnesses themselves; health_interpretation's
#   record=record is the DaySelections parameter, not a value.
# file -> sorted producer expressions (call name with its first argument, a keyword with its
# value, or a string prefix). Update only together with selection_witness's form lists.
PRODUCERS = {
    "app/core/archive_evidence.py": ["prefix 'raw.'", "prefix 'raw.'"],
    "app/core/plugin_health_contract.py": [
        "prefix 'reader.'",
        "prefix 'reader.'",
        "prefix 'reader.'",
        "prefix 's.'",
        "reader_witness(row.selected.origin, ...)",
    ],
    "app/core/plugin_metric_contract.py": [
        "prefix 'declared.'",
        "prefix 'reader.'",
        "prefix 'reader.'",
        "prefix 'reader.'",
    ],
    "app/parsers/common.py": ["prefix 'synthetic:'"],
    "app/parsers/identity.py": ["prefix 'synthetic:'", "prefix 'synthetic:'"],
    "app/services/dashboard_views/selected_build.py": [
        "evidence_id=sole_member",
        "evidence_members=members",
        "prefix 'evidence.'",
        "record=sole_member or 'evidence.' + summary.digest",
    ],
    "app/services/dashboard_views/selected_read.py": ["prefix 's.'"],
    "app/services/interpretation/canonical_daily.py": [
        "'evidence_id': raw_reference('google', raw.id, raw.payload_hash)",
        "'record': raw.google_data_point_id",
        "'record': str(row.id)",
        "raw_reference('google', ...)",
        "raw_reference('google', ...)",
        "raw_reference('google', ...)",
    ],
    "app/services/interpretation/google_daily_readers.py": [
        "raw_reference('google', ...)",
        "raw_reference('google', ...)",
        # The paid summary replay (_paid_summary_candidates): the same trace.scalars input
        # as google_summary_values' cold read, raw.google.<native UUID>.<payload SHA-256>,
        # MEMBER_FORMS "google" (a Google raw version, delivered unchanged).
        "raw_reference('google', ...)",
    ],
    "app/services/interpretation/google_summary_values.py": ["raw_reference('google', ...)"],
    "app/services/interpretation/health_interpretation.py": [
        "record=record",
        "record=record",
        "record=record",
        "record=record",
    ],
    "app/services/interpretation/interpretation_inputs.py": [
        "'record': raw.google_data_point_id",
        "record=raw.google_data_point_id",
    ],
    "app/services/interpretation/interpretation_intraday.py": [
        "raw_reference('google', ...)",
        "raw_reference('google', ...)",
        # E1 closing round: a pulse sample's sealed intraday term (offer_sample), the same
        # versioned Google raw reference as the step term's, raw.google.<native UUID>.
        # <payload SHA-256>, MEMBER_FORMS "google" (a Google raw version, unchanged).
        "raw_reference('google', ...)",
        "record=r['record']",
    ],
    "app/services/interpretation/interpretation_measures.py": ["record=str(row.id)"],
    "app/services/interpretation/interpretation_series.py": [
        # Run 4c removed RawMethodRows (its raw_reference lookup of cached observations):
        # the consumers take each term's origin from the sealed book instead.
        "record=member",
        "record=obs['evidence_id'] if traced else obs['record']",
    ],
    "app/services/interpretation/interpretation_sessions.py": ["record=str(item.id)"],
    "app/services/interpretation/interpretation_stats.py": [
        "x_records=[e['record'] for e in row['evidence']]",
        "y_records=[e['record'] for e in other['evidence']]",
    ],
    "app/services/providers/apple_sleep.py": [
        "projection_id('apple', ...)",
        "raw_reference('apple', ...)",
        "raw_reference('apple', ...)",
    ],
    "app/services/providers/apple_steps.py": ["raw_reference('apple', ...)"],
    "app/services/providers/garmin_daily_input.py": ["raw_reference('garmin', ...)"],
    "app/services/providers/garmin_daily_values.py": [
        "projection_id(archive, ...)",
        "raw_reference(archive, ...)",
    ],
    "app/services/providers/garmin_sleep_values.py": [
        "projection_id(archive, ...)",
        "raw_reference('garmin', ...)",
        "raw_reference(GARMIN.lower(), ...)",
        "raw_reference(archive, ...)",
    ],
    "app/services/providers/garmin_steps.py": [
        "projection_id(archive, ...)",
        "raw_reference(archive, ...)",
    ],
    "app/services/providers/umay_local_records.py": ["projection_id('demo', ...)"],
    "app/services/readers/health_evidence.py": [
        "prefix 'projection.'",
        "prefix 'projection.'",
        "prefix 'raw.'",
        "prefix 'raw.'",
        "reader_witness(origin, ...)",
    ],
    "app/services/readers/step_packets.py": ["raw_reference('google', ...)"],
}


def _producers(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            if name in VALUE_CALLS and not (
                name == "traced_session_id" and path.name != "selected_read.py"
            ):
                first = ast.unparse(node.args[0]) if node.args else ""
                found.append(f"{name}({first}, ...)" if node.args else f"{name}(...)")
            for keyword in node.keywords:
                if keyword.arg in VALUE_KEYWORDS:
                    found.append(f"{keyword.arg}={ast.unparse(keyword.value)}")
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in VALUE_KEYWORDS:
                    found.append(f"{ast.unparse(key)}: {ast.unparse(value)}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in VALUE_PREFIXES or node.value.startswith(("raw.{", "projection.{")):
                found.append(f"prefix {node.value!r}")
        elif isinstance(node, ast.JoinedStr):
            text = "".join(part.value for part in node.values if isinstance(part, ast.Constant))
            for prefix in VALUE_PREFIXES:
                if text.startswith(prefix) and prefix in ("raw.", "projection."):
                    found.append(f"prefix {prefix!r}")
    return sorted(found)


def test_every_selection_value_producer_is_classified():
    actual = {}
    for directory in PRODUCER_DIRECTORIES + ("app/parsers",):
        for path in sorted((ROOT / directory).rglob("*.py")):
            found = _producers(path)
            relative = str(path.relative_to(ROOT))
            if found or relative in PRODUCERS:
                actual[relative] = found
    assert actual == PRODUCERS, (
        "A producer of member, record or evidence values changed: classify its value form in "
        "app/services/umay/selection_witness.py (MEMBER_FORMS/RECORD_FORMS) and update PRODUCERS"
    )


SIGNER = ArchiveEvidence(bytes(range(32)))
HEX = "ab" * 32
ROW = str(UUID(int=0x1234))

KEYED = {
    "direct garmin": f"raw.garmin.17.{HEX}",
    "direct apple": f"raw.apple.3.{HEX}",
    "direct at the largest signed 64-bit id": f"raw.garmin.{2**63 - 1}.{HEX}",
    "multi-member set": f"evidence.{HEX}",
}
UNCHANGED = {
    "google raw": f"raw.google.{ROW}.{HEX}",
    "projection": f"projection.garmin.sleep.{ROW}.{HEX}",
    "demo projection": f"projection.demo.steps.{ROW}.{HEX}",
    "row uuid": ROW,
    "google synthetic id": f"synthetic:{HEX}",
    "google v2 synthetic id": f"synthetic:v2s:{HEX}",
    "google resource name": "users/me/dataTypes/steps/dataPoints/synthetic-a",
    "google hollow name": "users/me/dataTypes/sleep/dataPoints/@2026-09-29T07:00:00Z",
    "fixture name": "synthetic/steps/one",
    "google name holding a hash": f"synthetic/daily-resting-heart-rate/{HEX}-None-2026-09-29-0",
    "google data point id holding hex": f"users/me/dataTypes/steps/dataPoints/{HEX}",
    # Round 3, N1: legitimate resource paths still pass, whatever case their hex is in.
    "google data point id holding upper hex": f"users/me/dataTypes/steps/dataPoints/{HEX.upper()}",
    "google name with a dotted short part": "users/me/dataTypes/steps/dataPoints/v1.ab12cd",
    "google name with a time": "users/me/dataTypes/heart-rate/dataPoints/2026-09-29T07:00:00.5Z",
    "google name with a colon": "users/me/dataTypes/steps/dataPoints/derived:com.example:1234",
    # Only a whole name of a generated shape refuses. A name that
    # merely contains a HealthOS-looking part, or hex of another length, is a Google name. Such a
    # value is never a member (members are built by HealthOS), only a ``record``.
    **(
        GOOGLE_NAMES := {
            "reviewer: 32 hex": "550E8400E29B41D4A716446655440000",
            "reviewer: dotted label then hex then text": (
                "users/me/dataTypes/daily-resting-heart-rate/dataPoints/"
                "com.example.fit:550E8400E29B41D4A716446655440000-sample"
            ),
            "reviewer: dotted label then hex": (
                "users/me/dataTypes/daily-resting-heart-rate/dataPoints/"
                "com.example.fit.550E8400E29B41D4A716446655440000"
            ),
            "set prefix with 63 hex": f"evidence.{HEX[:63]}",
            "unknown label then hex": f"lab.{HEX}",
            "unknown dotted label then hex": f"lab.garmin.17.{HEX}",
            "upper-case unknown label": f"LAB.{HEX.upper()}",
            "32 hex": "0123456789abcdef" * 2,
            "40 hex": "d" * 40,
            "path holding a direct member": f"users/me/dataPoints/raw.garmin.12.{HEX}",
            "path holding an upper-case member": f"users/me/dataPoints/RAW.GARMIN.12.{HEX.upper()}",
            "path holding a set record": f"users/me/x/evidence.{HEX}-1",
            "text holding a member": f"note raw.apple.3.{HEX}",
            # Only kaynak- is ever shortened; cihaz- is always 64.
            "short device token": "cihaz-deadbeef",
            # Round 8: the documents' limits. An upper-case UUID is no listed shape; only C0
            # controls are excluded, so U+007F passes.
            "upper-case uuid": ROW.upper(),
            "name holding U+007F": "users/me/dataPoints/a\x7fb",
        }
    ),
}
REFUSED = {
    "bare digest": HEX,
    "plugin reader witness": f"reader.{HEX}",
    "plugin declared witness": f"declared.{HEX}",
    "direct with zero id": f"raw.garmin.0.{HEX}",
    "direct with uppercase hex": f"raw.apple.1.{HEX.upper()}",
    "google raw without uuid": f"raw.google.7.{HEX}",
    "unknown archive": f"raw.fitbit.1.{HEX}",
    "session id": f"s.{HEX}",
    "fit record id": f"fit:synthetic:{HEX}",
    "unknown synthetic version": f"synthetic:v3:{HEX}",
    "empty": "",
    "control character": "users/me\x00",
    "google name longer than 1024": "users/me/dataTypes/steps/dataPoints/" + "x" * 1100,
    # Round 3, N1 (narrowed in round 4): whole generated shapes in any letter case.
    "upper-case FIT device name": f"GARMIN.FIT.{HEX}",
    "sleep choice key": f"sleep.{HEX[:32]}",
    "keyed label": f"kind-{HEX}",
    "source fingerprint": f"kaynak-{HEX}",
    "short coverage source fingerprint": f"kaynak-{HEX[:8]}",
    "device source fingerprint": f"cihaz-{HEX}",
    "provider or source code": f"OTHER.{HEX[:16]}",
    "plugin witness": f"record.plugin.{ROW}.{HEX}",
    "upper-case bare digest": HEX.upper(),
    "mixed-case bare digest": "Ab" * 32,
    "upper-case witness shape": f"Raw.garmin.17.{HEX}",
    # Round 3, B3: the numeric bound the signer applies (2**63 and up, 20 digits).
    "direct id at 2**63": f"raw.garmin.{2**63}.{HEX}",
    "direct id with 20 digits": f"raw.apple.{10**19}.{HEX}",
}


@pytest.mark.parametrize("value", KEYED.values(), ids=KEYED.keys())
def test_keyed_forms_change_and_keep_their_length(value):
    witness = SelectionWitness(SIGNER)
    mapped = witness.record(value)
    assert mapped != value and len(mapped) == len(value)
    assert mapped.rsplit(".", 1)[0] == value.rsplit(".", 1)[0]


@pytest.mark.parametrize("value", UNCHANGED.values(), ids=UNCHANGED.keys())
def test_unchanged_forms_pass_as_they_are(value):
    assert SelectionWitness(SIGNER).record(value) == value


@pytest.mark.parametrize("value", GOOGLE_NAMES.values(), ids=GOOGLE_NAMES.keys())
def test_a_google_name_is_never_a_member(value):
    with pytest.raises(ValueError):
        SelectionWitness(SIGNER).member(value)


@pytest.mark.parametrize("value", REFUSED.values(), ids=REFUSED.keys())
def test_any_other_form_refuses_the_read(value):
    witness = SelectionWitness(SIGNER)
    with pytest.raises(ValueError):
        witness.record(value)
    with pytest.raises(ValueError):
        witness.member(value)


def test_member_lists_accept_only_archive_ids():
    witness = SelectionWitness(SIGNER)
    for value in (f"evidence.{HEX}", ROW, f"synthetic:{HEX}", "users/me/dataPoints/a"):
        with pytest.raises(ValueError):
            witness.members([value])
    assert set(MEMBER_FORMS) < set(RECORD_FORMS)
    assert form(f"raw.garmin.1.{HEX}", MEMBER_FORMS) == "direct"


def test_set_record_equals_the_keyed_digest_of_the_same_set():
    """The observation's record and its evidence.digest stay linkable, as in plain form."""
    witness = SelectionWitness(SIGNER)
    assert witness.record(f"evidence.{HEX}") == "evidence." + witness.digest(HEX)


@pytest.mark.parametrize("value", REFUSED.values(), ids=REFUSED.keys())
def test_form_class_describes_without_any_part_of_the_value(value):
    from app.services.umay.selection_witness import (
        FORM_CATEGORIES,
        UnsendableForm,
        form_category,
        form_class,
    )

    described = form_class(value)
    # Round 3, N2: no exact length either; the category is a fixed code.
    assert "length" not in described and str(len(value)) not in described.replace("1024", "")
    assert form_category(value) in FORM_CATEGORIES and form_category(value) != "unclassified"
    # The description is fixed words only: no 8-character piece of the value appears in it.
    assert not any(value[i : i + 8] in described for i in range(max(0, len(value) - 7)))
    with pytest.raises(UnsendableForm) as error:
        SelectionWitness(SIGNER).record(value)
    assert error.value.form_class == described
    assert error.value.category == form_category(value)
    assert not value or value not in str(error.value)


@pytest.mark.parametrize("value", [f"raw.garmin.{2**63}.{HEX}", f"raw.apple.{10**19}.{HEX}"])
def test_an_out_of_bound_direct_id_refuses_before_the_signer(value, monkeypatch):
    """Round 3, B3: the classifier and the signer share one bound, so such an id is an
    unsendable form (the read names that cause), never a signer error."""
    from app.core.archive_evidence import MAX_DIRECT_ID, direct_identifier
    from app.services.umay.selection_witness import UnsendableForm

    assert direct_identifier(MAX_DIRECT_ID) and not direct_identifier(MAX_DIRECT_ID + 1)
    with pytest.raises(ValueError, match="identifier"):
        SIGNER.version("garmin", "direct", MAX_DIRECT_ID + 1, HEX)

    def unreachable(*args):
        raise AssertionError("the signer was reached")

    witness = SelectionWitness(SIGNER)
    monkeypatch.setattr(ArchiveEvidence, "version", unreachable)
    for convert in (witness.record, witness.member):
        with pytest.raises(UnsendableForm):
            convert(value)


def test_refusal_carries_the_field_path_of_each_surface():
    from app.services.umay.selection_witness import UnsendableForm

    witness, bad = SelectionWitness(SIGNER), f"s.{HEX}"
    cases = {
        "summaries[].evidence[].record": {
            "summaries": [{"kind": "baseline", "evidence": [{"record": bad}]}]
        },
        "summaries[].pairs[].x_records[]": {
            "summaries": [{"kind": "relationship", "pairs": [{"x_records": [bad]}]}]
        },
        "summaries[].total_evidence.ids[]": {
            "summaries": [
                {"kind": "selected_sleep", "total_evidence": {"ids": [bad]}, "sessions": []}
            ]
        },
    }
    for path, reply in cases.items():
        with pytest.raises(UnsendableForm) as error:
            witness.interpretation(reply)
        assert error.value.path == path
    with pytest.raises(UnsendableForm) as error:
        witness.derived_day({"result": {"selected": {"steps": {"evidence": {"ids": [bad]}}}}})
    # Round 4: metric segments are a placeholder, so the local line is category-only.
    assert error.value.path == "derived.days[].result.selected.{metric}.evidence.ids[]"
    with pytest.raises(UnsendableForm) as error:
        witness.daily_selection({"sleep_seconds": {"evidence": {"digest": "short"}}})
    assert error.value.path == "days[].selection.{metric}.evidence.digest"


# Round 3 sweep (review B2): every string-bearing field of every reply model the selection mapping
# covers, enumerated from the models themselves. A field is either mapped (a value outside the
# form table refuses the read) or passes with a stated reason. A new field, or a new summary
# kind, fails here until it is classified; an unmapped id-bearing field cannot slip through.
MAPPED_PATHS = {
    # interpretation pages (schema 2)
    *(
        f"summaries[{kind}].evidence[].record"
        for kind in ("Baseline", "SleepSummary", "Intraday", "SessionSummary", "Longitudinal")
    ),
    # A kind outside SUMMARY_KINDS refuses the read.
    *(
        f"summaries[{kind}].kind"
        for kind in (
            "Baseline",
            "SleepSummary",
            "SelectedSleepSummary",
            "EmptySelectedSleep",
            "SelectedSleepIssue",
            "Intraday",
            "SessionSummary",
            "Longitudinal",
            "Relationship",
        )
    ),
    "summaries[Baseline].evidence_digest",
    "summaries[SessionSummary].overlaps[]",
    "summaries[Relationship].pairs[].x_records[]",
    "summaries[Relationship].pairs[].y_records[]",
    "summaries[Relationship].pairs[].x_evidence_digest",
    "summaries[Relationship].pairs[].y_evidence_digest",
    "summaries[SelectedSleepSummary].total_evidence.ids[]",
    "summaries[SelectedSleepSummary].total_evidence.digest",
    "summaries[SelectedSleepSummary].main_session_id",
    "summaries[SelectedSleepSummary].main_session_key",
    "summaries[SelectedSleepSummary].sessions[].session_key",
    "summaries[SelectedSleepSummary].sessions[].session_id",
    "summaries[SelectedSleepSummary].sessions[].evidence.ids[]",
    "summaries[SelectedSleepSummary].sessions[].evidence.digest",
    "selected_interpretation.cells[InterpretationSelectionCell].evidence_digest",
    # daily: derived.days[].result
    "result.selected.{}.evidence.ids[]",
    "result.selected.{}.evidence.digest",
    "result.sleep.main_session_key",
    "result.sleep.sessions[].key",
    "result.sleep.sessions[].session_id",
    "result.sleep.sessions[].evidence.ids[]",
    "result.sleep.sessions[].evidence.digest",
    "result.streams[].observations[].record",
    "result.streams[].observations[].evidence_id",
    "result.streams[].observations[].evidence_members[]",
    "result.streams[].observations[].evidence.ids[]",
    "result.streams[].observations[].evidence.digest",
    "result.manual_profile[].observations[].record",
    # daily: days[].selection
    "selection.{}.evidence.ids[]",
    "selection.{}.evidence.digest",
}
# Every passing field is pinned by its FULL path with its reason, so a
# new nested field never inherits approval from a leaf name. Paths: ``result.`` is
# ``derived.days[].result``, ``selection.`` is ``days[].selection``, ``{}`` a metric key,
# ``[Class]`` a union member. Plain hashes among them are the remaining plain forms (report).
PASS_FIELDS: dict[str, str] = json.loads(
    (ROOT / "tests" / "fixtures" / "umay_reply_pass_fields.json").read_text()
)
# Opaque boundaries: JSON values that are Google's or a method's own, delivered as is. Each is one
# pinned path (the reply models type them as JsonValue); the emitted-shape test checks that no
# string anywhere inside one has a shape HealthOS generates. ``provider_scope`` is typed and walked.
JSON_FIELDS = ("source_metadata", "measurement_metadata", "method_details")
SUMMARY_DEFAULTS = {
    "Baseline": {"kind": "baseline"},
    "SleepSummary": {"kind": "sleep"},
    "SelectedSleepSummary": {"kind": "selected_sleep", "total_evidence": {}, "sessions": []},
    "EmptySelectedSleep": {"kind": "selected_sleep"},
    "SelectedSleepIssue": {"kind": "selected_sleep_issue"},
    "Intraday": {"kind": "intraday"},
    "SessionSummary": {"kind": "session"},
    "Longitudinal": {"kind": "longitudinal"},
    "Relationship": {"kind": "relationship", "pairs": []},
}


_LITERALS = True  # tests/fixtures/umay_reply_pass_fields.json was written with and without
KEY_TYPES: dict[str, object] = {}  # dictionary key path -> key annotation (filled by the walk)


def _string_paths(annotation, path):
    import dataclasses
    import types
    import typing

    from pydantic import BaseModel

    if isinstance(annotation, typing.TypeAliasType):
        if annotation.__name__ == "JsonValue":
            yield path
            return
        annotation = annotation.__value__
    origin, args = typing.get_origin(annotation), typing.get_args(annotation)
    if annotation is str:
        yield path
    elif origin is typing.Literal:
        # A fixed string vocabulary is still a string the reply carries; pinned like any other.
        if _LITERALS and any(isinstance(arg, str) for arg in args):
            yield path
    elif origin is typing.Annotated:
        yield from _string_paths(args[0], path)
    elif origin in (typing.Union, types.UnionType):
        for arm in args:
            yield from _string_paths(arm, path)
    elif origin in (list, tuple):
        yield from _sequence_paths(args, path)
    elif origin is dict:
        # Round 5: a dictionary's keys are strings the reply carries too (``.{key}``); their
        # annotation is kept for the key vocabulary check on emitted replies.
        KEY_TYPES[path + ".{key}"] = args[0]
        yield from _string_paths(args[0], path + ".{key}")
        yield from _string_paths(args[1], path + ".{}")
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield from _model_paths(annotation, path)
    elif dataclasses.is_dataclass(annotation):
        hints = typing.get_type_hints(annotation)
        for item in dataclasses.fields(annotation):
            yield from _string_paths(hints[item.name], f"{path}.{item.name}")


def _sequence_paths(args, path):
    from pydantic import BaseModel

    arms = [arm for arm in args if arm is not Ellipsis]
    models = [arm for arm in _arms(arms) if isinstance(arm, type) and issubclass(arm, BaseModel)]
    if len(models) > 1:
        for model in models:
            yield from _model_paths(model, f"{path}[{model.__name__}]")
    else:
        for arm in arms:
            yield from _string_paths(arm, path + "[]")


def _arms(annotations):
    """Union members, through type aliases, in order."""
    import types
    import typing

    for annotation in annotations:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        if typing.get_origin(annotation) in (typing.Union, types.UnionType):
            yield from _arms(typing.get_args(annotation))
        else:
            yield annotation


def _model_paths(model, path):
    for name, info in model.model_fields.items():
        if info.exclude is True:
            continue  # never in the reply (CanonicalSelectedDay.input_members)
        if name in JSON_FIELDS:
            yield f"{path}.{name}".lstrip(".")  # opaque JSON, pinned as one path
            continue
        yield from _string_paths(info.annotation, f"{path}.{name}".lstrip("."))


def reply_field_paths() -> set[str]:
    from app.services.interpretation.canonical_types import CandidateCell, CanonicalSelectedDay
    from app.services.interpretation.interpretation_types import Interpretation, Refusal

    found = set(_model_paths(Interpretation, "")) | set(_model_paths(Refusal, ""))
    found |= set(_model_paths(CanonicalSelectedDay, "result"))
    # days[].selection: a CandidateCell summary per metric, plus the day's selection key.
    found |= set(_model_paths(CandidateCell, "selection.{}")) | {"selection.{}.selection_key"}
    # days[].selection is keyed by metric, like derived.days[].result.selected.
    KEY_TYPES["selection.{key}"] = KEY_TYPES["result.selected.{key}"]
    return found | {"selection.{key}"}


def _build(segments: list[str], leaf):
    if not segments:
        return leaf
    head, rest = segments[0], segments[1:]
    if head == "[]":
        return [_build(rest, leaf)]
    if head.startswith("["):
        return [SUMMARY_DEFAULTS.get(head[1:-1], {}) | _build(rest, leaf)]
    if head == "{}":
        return {"steps": _build(rest, leaf)}
    if head == "{key}":
        return {leaf: {}}
    inner = _build(rest, leaf)
    if head == "selected_interpretation" and isinstance(inner, dict):
        inner = {"cells": []} | inner
    return {head: inner}


def _reply_with(path: str, leaf):
    segments = [part for part in re.split(r"(\[[^\]]*\]|\.)", path) if part and part != "."]
    reply = _build(segments, leaf)
    witness = SelectionWitness(SIGNER)
    if path.startswith("result."):
        return lambda: witness.derived_day(reply)
    if path.startswith("selection."):
        return lambda: witness.daily_selection(reply["selection"])
    return lambda: witness.interpretation(reply)


def test_every_reply_field_is_mapped_or_passes_for_a_stated_reason():
    paths = reply_field_paths()
    kinds = {re.match(r"summaries\[(\w+)\]", p)[1] for p in paths if p.startswith("summaries[")}
    assert kinds == set(SUMMARY_DEFAULTS)
    assert not MAPPED_PATHS & PASS_FIELDS.keys()
    assert paths == MAPPED_PATHS | PASS_FIELDS.keys(), (
        "A reply field is neither mapped nor classified by its full path: map it in "
        "selection_witness.py and add it to MAPPED_PATHS, or add the full path to "
        "tests/fixtures/umay_reply_pass_fields.json with the reason it carries no HealthOS id",
        sorted(paths ^ (MAPPED_PATHS | PASS_FIELDS.keys())),
    )


BAD = f"S.{HEX}"  # a generated shape in another case: refused by every mapped field


@pytest.mark.parametrize("path", sorted(MAPPED_PATHS))
def test_each_mapped_field_refuses_a_value_outside_the_form_table(path):
    from app.services.umay.selection_witness import UnsendableForm

    with pytest.raises(UnsendableForm):
        _reply_with(path, BAD)()


@pytest.mark.parametrize(
    "path", sorted(p for p in reply_field_paths() if p not in MAPPED_PATHS and "{}" not in p[-3:])
)
def test_each_passing_field_is_really_left_as_it_is(path):
    """The classification is true: a field listed as passing is not mapped (if it ever is, move
    it to MAPPED_PATHS so the refusal is pinned)."""
    mapped = _reply_with(path, BAD)()
    assert BAD in json.dumps(mapped)


def emitted_paths(value, path="", keys=None, json_strings=None):
    """String-leaf paths of an emitted reply part, in the inventory's notation. A dictionary the
    inventory types as one (``.{key}``) yields its keys' path and its values under ``.{}``;
    ``keys`` collects its actual keys, ``json_strings`` every string inside an opaque value."""
    inventory = MAPPED_PATHS | PASS_FIELDS.keys()
    if any(path.endswith("." + name) for name in JSON_FIELDS):
        if json_strings is not None:
            json_strings.extend(text for _, text in _all_strings(value))
        yield path
    elif isinstance(value, dict) and path + ".{key}" in inventory:
        yield path + ".{key}"
        if keys is not None:
            keys.setdefault(path + ".{key}", set()).update(value)
        for item in value.values():
            yield from emitted_paths(item, path + ".{}", keys, json_strings)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from emitted_paths(item, f"{path}.{key}", keys, json_strings)
    elif isinstance(value, list):
        for item in value:
            yield from emitted_paths(item, path + "[]", keys, json_strings)
    elif isinstance(value, str):
        yield path


def _all_strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield None, key
            yield from _all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_strings(item)
    elif isinstance(value, str):
        yield None, value


def check_keys(keys: dict[str, set]) -> None:
    """Literal-typed keys stay in their vocabulary; free string keys (Google's sleep stage labels)
    never have a shape HealthOS generates."""
    import typing

    from app.services.umay.selection_witness import generated_shape

    reply_field_paths()
    for path, found in keys.items():
        annotation = KEY_TYPES[path]
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        if typing.get_origin(annotation) is typing.Literal:
            assert found <= set(typing.get_args(annotation)), (path, found)
        else:
            assert not [key for key in found if generated_shape(key)], path


async def test_the_emitted_daily_shape_is_inside_the_inventory(sessions):
    """The daily card and selection summaries are partly assembled by hand (codex_health), so
    the model inventory alone could miss a field: every string the real reply carries in those
    two parts must have a pinned full path."""
    from datetime import UTC, datetime, timedelta

    from derived_records import DAY, T0, store, summary
    from derived_records import sleep as google_sleep
    from derived_records import steps as google_steps
    from support.selection_recipient import keyed_settings
    from test_umay_selection_witness import seed_garmin

    from app.models.manual import ManualMeasurement
    from app.services.umay.codex_health import read_health

    await seed_garmin(sessions, 2)
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "r", DAY, beatsPerMinute=61))
    await store(sessions, "steps", google_steps("s", 70, T0))
    await store(
        sessions, "sleep", google_sleep("n", T0 - timedelta(hours=6), T0 - timedelta(hours=1))
    )
    async with sessions.begin() as session:
        moment = datetime(DAY.year, DAY.month, DAY.day, 9, tzinfo=UTC)
        session.add(ManualMeasurement(metric="weight", value=70.0, measured_at=moment))
    window = {"start_date": str(DAY - timedelta(days=1)), "end_date": str(DAY), "timezone": "UTC"}
    reply = await read_health(sessions, {"action": "daily", **window}, settings=keyed_settings())
    emitted, keys, inside = set(), {}, []
    for day in reply["derived"]["days"]:
        emitted |= set(emitted_paths(day["result"], "result", keys, inside))
    for day in reply["days"]:
        emitted |= set(emitted_paths(day.get("selection", {}), "selection", keys, inside))
    inventory = MAPPED_PATHS | PASS_FIELDS.keys()
    check_keys(keys)
    assert "result.selected.{key}" in keys and inside
    from app.services.umay.selection_witness import generated_shape

    assert not [text for text in inside if generated_shape(text)]
    assert {"result.streams[].observations[].record", "selection.{}.evidence.digest"} <= emitted
    assert emitted <= inventory, sorted(emitted - inventory)


def test_dictionary_keys_and_the_typed_scope_are_walked():
    """A ``dict[str, int]`` yields a path for its keys, and the typed
    provider scope is walked, so a new ScopePart field needs a classification."""
    from pydantic import BaseModel

    from app.core.provider_scope import ProviderScope

    class Probe(BaseModel):
        counts: dict[str, int]
        scope: ProviderScope

    paths = set(_model_paths(Probe, "probe"))
    assert "probe.counts.{key}" in paths
    assert {"probe.scope.parts[].surface", "probe.scope.parts[].excluded[].reason"} <= paths
    assert {"provider_scope.parts[].surface", "selection.{key}"} <= reply_field_paths()


def test_every_sleep_choice_key_producer_is_classified():
    found = {}
    for directory in PRODUCER_DIRECTORIES:
        for path in (ROOT / directory).rglob("*.py"):
            calls = sum(
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", None)) == "session_key"
                for node in ast.walk(ast.parse(path.read_text()))
            )
            if calls:
                found[str(path.relative_to(ROOT))] = calls
    assert found == {
        "app/services/dashboard_views/explanation_sleep.py": 1,
        "app/services/dashboard_views/selected_build.py": 1,
        "app/services/dashboard_views/sleep_sessions.py": 2,
    }
