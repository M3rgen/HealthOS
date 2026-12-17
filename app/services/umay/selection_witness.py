"""Keyed selection evidence on the way out to Umay (P07/P08; owner decisions D1-A, D2-A).

The derived cache, dashboard, CSV and plugin host keep the plain stored values. Only the
copy Umay receives is mapped, field by known field, never by walking names:

* a direct Garmin/Apple member ``raw.<provider>.<id>.<stored body sha>`` becomes the P10
  archive witness of the same stored version (``raw.<provider>.<id>.<tag>``);
* every set digest becomes ``signer.digest("set", plain)``;
* a sleep session id ``s.<plain>`` becomes ``s.`` + ``signer.digest("session", plain)``;
* a sleep choice key becomes an installation-keyed label of the same width;
* the daily input size is rounded up to a 64 KiB multiple;
* a multi-member stream's ``record`` ``evidence.<plain set digest>`` becomes
  ``evidence.`` + ``signer.digest("set", plain)``, equal to that observation's keyed digest.

Mapping is total over value forms (``MEMBER_FORMS``, ``RECORD_FORMS``): a value of any other
form refuses the read instead of passing through (round 2, review B1).

Keyed tags keep their length and equality. Daily reply sizing uses the rounded input size."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from app.core.archive_evidence import ArchiveEvidence, direct_identifier
from app.core.config import Settings

from .archive_cursor import archive_evidence

INPUT_BUCKET_BYTES = 64 * 1024

_HEX = "[0-9a-f]{64}"
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The numeric bound is archive_evidence.direct_identifier's (tur 3, B3): a 19-digit id at or above
# 2**63 is no direct form, so it refuses here before the signer is reached.
_DIRECT = re.compile(rf"raw\.(garmin|apple)\.([1-9][0-9]{{0,18}})\.({_HEX})")
_SET_RECORD = re.compile(rf"evidence\.({_HEX})")
_HEX_ONLY = re.compile(_HEX)
# Every member form a producer emits (plugin_evidence_codec._ARCHIVE_ID lists what the codec
# accepts). Keyed: direct Garmin/Apple versions. Unchanged: a Google raw version (Google bodies
# are delivered whole) and a projection id (its preimage is normalized values Umay may read).
# ``declared.`` and ``reader.`` witnesses are plugin-contract values that no selection reply
# carries; they are refused rather than sent unkeyed.
MEMBER_FORMS = {
    "direct": _DIRECT,
    "google": re.compile(rf"raw\.google\.{_UUID}\.{_HEX}"),
    "projection": re.compile(
        rf"projection\.(?:apple|garmin|google|demo|fit)\.[a-z0-9_-]+\.[a-z0-9-]+\.{_HEX}"
    ),
}
# A ``record`` is a member, a multi-member set (keyed), a normalized row's UUID, or a Google
# record id: ``synthetic:[v2s:]<sha256 of delivered fields>`` or Google's own resource name,
# which is part of the Google body the archive pages deliver whole. A Google name is refused
# (``google_name``) only when the WHOLE name, in any letter case, has one of the shapes HealthOS
# itself generates (``GENERATED_SHAPES``), so a Google-supplied name can never be mistaken for, or
# stand in for, a HealthOS value. Labels or hex inside a longer name are Google's.
# A new hash-bearing producer is caught by tests/test_umay_selection_forms.py.
RECORD_FORMS = {
    **MEMBER_FORMS,
    "set": _SET_RECORD,
    "row": re.compile(_UUID),
    # v1 ``synthetic:<hex>`` (parsers/common.source_id) and v2 ``synthetic:v2s:<hex>``
    # (parsers/identity.new_record_id, spare_record_id): hashes of the Google record's own
    # delivered fields and data source.
    "google_synthetic": re.compile(rf"synthetic:(?:v2s:)?{_HEX}"),
    "google_name": re.compile(r"[^\x00-\x1f]{1,1024}"),
}
_H64, _H32, _H16, _H8 = "[0-9a-f]{64}", "[0-9a-f]{32}", "[0-9a-f]{16}", "[0-9a-f]{8}"
# Every whole-value shape HealthOS generates, with its producer. Matched case-insensitively.
GENERATED_SHAPES = {
    # A SHA-256 or HMAC-SHA-256: set, session and cursor digests and tags
    # (plugin_evidence_codec.canonical_digest, archive_evidence.ArchiveEvidence.digest).
    "bare digest": rf"{_H64}",
    # health_evidence.raw_reference, archive_evidence.version (Garmin/Apple ids, Google and FIT
    # UUIDs): raw.<archive>.<integer or UUID>.<64 hex>.
    "archive member": rf"raw\.[a-z0-9_-]+\.[0-9a-z-]+\.{_H64}",
    # health_evidence.projection_id: projection.<archive>.<kind>.<UUID>.<64 hex>.
    "projection id": rf"projection\.[a-z0-9_-]+\.[a-z0-9_-]+\.{_UUID}\.{_H64}",
    # archive_evidence.version (plugin), archive_pages manual witness.
    "plugin or manual witness": rf"record\.(?:plugin|manual)\.{_UUID}\.{_H64}",
    # plugin_health_contract.reader_witness, plugin_metric_contract declared ids.
    "plugin witness": rf"(?:reader|declared)\.{_H64}",
    # selected_build: a multi-member stream's record; selected_read.traced_session_id.
    "set record": rf"evidence\.{_H64}",
    "session id": rf"s\.{_H64}",
    # sleep_sessions: the sleep choice key.
    "sleep choice key": rf"sleep\.{_H32}",
    # archive_evidence.label.
    "keyed label": rf"(?:kind|channel|device)-{_H64}",
    # canonical_daily/interpretation_inputs source fingerprints; coverage keeps 8 hex.
    # Only ``kaynak-`` is ever shortened (coverage_reading); ``cihaz-`` is always 64 (round 5).
    "source fingerprint": rf"kaynak-(?:{_H64}|{_H8})|cihaz-{_H64}",
    # selected_read.provider_code / source_precedence: OTHER.<16 hex>.
    "provider or source code": rf"other\.{_H16}",
    # FIT: file id, device package names, the file record's name, parsed record ids.
    "FIT name": (
        rf"fit\.{_UUID}\.{_H64}|(?:garmin\.)?fit\.{_H64}|garmin-fit:file:{_H64}"
        rf"|fit:synthetic:(?:v2s:)?{_H64}"
    ),
    # A synthetic id in any other version or case than the two accepted above.
    "Google id of an unknown version": rf"synthetic:(?:[a-z0-9]+:)?{_H64}",
}
_GENERATED = [
    (label, re.compile(pattern, re.IGNORECASE)) for label, pattern in GENERATED_SHAPES.items()
]
_CONTROL = re.compile(r"[\x00-\x1f]")


def generated_shape(value: str) -> str | None:
    """The label of the HealthOS shape the whole ``value`` has, in any letter case."""
    return next((label for label, shape in _GENERATED if shape.fullmatch(value)), None)


def google_name(value: str) -> bool:
    """A Google resource name as Google wrote it, not a value of a shape HealthOS generates."""
    return generated_shape(value) is None


# What a refusal tells the owner (in the reply, so also the model): one of these fixed codes and
# nothing else about the value (tur 3, N2). The local log adds the field path and the traits.
FORM_CATEGORIES = (
    "not_text",
    "empty",
    "bare_digest",
    "healthos_shape",
    "too_long",
    "control_characters",
    "digest",
    "session_id",
    "input_size",
    "sleep_choice",
    "summary_kind",
    "unclassified",
)


class UnsendableForm(ValueError):
    """A value outside the form table. It carries where it was found (``path``), a description
    of its form (``form_class``) and a fixed ``category``, never the value, any part of it or its
    exact length."""

    def __init__(self, form_class: str, category: str):
        super().__init__("Unmapped selection evidence form")
        self.form_class = form_class
        self.category = category if category in FORM_CATEGORIES else "unclassified"
        self.path = ""


def _traits(value: object) -> list[tuple[str, str]]:
    """(category, words) for each trait; the first is why a value is refused."""
    if not isinstance(value, str):
        return [("not_text", f"not text ({type(value).__name__})")]
    if not value:
        return [("empty", "empty")]
    traits = []
    shape = generated_shape(value)
    if shape is not None:
        traits.append(("bare_digest" if shape == "bare digest" else "healthos_shape", shape))
    elif "/" in value:
        traits.append(("unclassified", "google name"))
    if len(value) > 1024:
        traits.append(("too_long", "longer than 1024"))
    if _CONTROL.search(value):
        traits.append(("control_characters", "control characters"))
    return traits or [("unclassified", "unclassified")]


def form_traits(value: object) -> str:
    """What kind of value this is, in words that hold no part of it (for counts and logs)."""
    return ", ".join(words for _, words in _traits(value))


def form_category(value: object) -> str:
    """The fixed code (``FORM_CATEGORIES``) of the first reason ``value`` is refused."""
    traits = _traits(value)
    reasons = [code for code, _ in traits if code != "unclassified"]
    return reasons[0] if reasons else "unclassified"


def form_class(value: object) -> str:
    """``form_traits`` for the local log line of one refusal; no length (tur 3, N2)."""
    return form_traits(value)


def form(value: object, forms: dict[str, re.Pattern[str]]) -> str:
    """The name of the first form ``value`` has; ``UnsendableForm`` if it has none."""
    if isinstance(value, str):
        for name, pattern in forms.items():
            if _has_form(name, pattern, value):
                return name
    raise UnsendableForm(form_class(value), form_category(value))


def _has_form(name: str, pattern: re.Pattern[str], value: str) -> bool:
    match = pattern.fullmatch(value)
    if match is None:
        return False
    if name == "direct":
        return direct_identifier(int(match[2]))
    return name != "google_name" or google_name(value)


@contextmanager
def _at(segment: str) -> Iterator[None]:
    """Prefix the field path of a refusal raised inside, as it travels outwards."""
    try:
        yield
    except UnsendableForm as error:
        error.path = segment + error.path
        raise


@dataclass(frozen=True)
class SelectionWitness:
    signer: ArchiveEvidence

    def member(self, value: str | None) -> str | None:
        """An evidence id (``evidence_id``); ``None`` where a stream has no sole member."""
        return None if value is None else self._member(value)

    def _member(self, value: str) -> str:
        # A known unkeyed form passes; anything else, an out-of-bound direct id included,
        # refuses in ``form`` before the signer is reached.
        match = _DIRECT.fullmatch(value) if form(value, MEMBER_FORMS) == "direct" else None
        if match is None:
            return value
        return self.signer.version(match[1], "direct", int(match[2]), match[3])

    def members(self, values: list[str]) -> list[str]:
        """``ids[]`` and ``evidence_members[]``."""
        with _at("[]"):
            return [self._member(value) for value in values]

    def record(self, value: str | None) -> str | None:
        """A ``record``: a member, ``evidence.<set digest>``, a row UUID or a Google id."""
        return None if value is None else self._record(value)

    def _record(self, value: str) -> str:
        kind = form(value, RECORD_FORMS)
        if kind == "set":
            return "evidence." + self.signer.digest("set", value.removeprefix("evidence."))
        return self._member(value) if kind in MEMBER_FORMS else value

    def records(self, values: list[str]) -> list[str]:
        """``x_records[]``/``y_records[]`` of a relationship pair and a session's ``overlaps[]``."""
        with _at("[]"):
            return [self._record(value) for value in values]

    def digest(self, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _HEX_ONLY.fullmatch(value) is None:
            raise UnsendableForm("digest, " + form_class(value), "digest")
        return self.signer.digest("set", value)

    def session(self, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _HEX_ONLY.fullmatch(value.removeprefix("s.")) is None:
            raise UnsendableForm("session id, " + form_class(value), "session_id")
        if not value.startswith("s."):
            raise UnsendableForm("session id without s., " + form_class(value), "session_id")
        return "s." + self.signer.digest("session", value[2:])

    def choice(self, value: str) -> str:
        try:
            return self.signer.sleep_choice(value)
        except ValueError:
            raise UnsendableForm("invalid sleep choice", "sleep_choice") from None

    def optional_choice(self, value: str | None) -> str | None:
        return None if value is None else self.choice(value)

    def evidence(self, value: dict | None) -> dict | None:
        """A traced evidence object: up to 64 ids, the full count, digest, completeness."""
        if value is None:
            return None
        return _with(value, ids=self.members, digest=self.digest)

    # daily

    def daily_selection(self, cells: dict[str, dict]) -> dict[str, dict]:
        """``days[].selection``: one summarized cell per metric."""
        mapped = {}
        for metric, cell in cells.items():
            # Round 4: a placeholder, not the metric, so the local log line is category-only.
            with _at("days[].selection.{metric}"):
                mapped[metric] = _with(cell, evidence=self.evidence)
        return mapped

    @staticmethod
    def input_size(value: int | None) -> int | None:
        if value is None:
            return None
        if type(value) is not int or value < 0:
            raise UnsendableForm("invalid input size", "input_size")
        return ((value + INPUT_BUCKET_BYTES - 1) // INPUT_BUCKET_BYTES) * INPUT_BUCKET_BYTES

    def derived_day(self, item: dict) -> dict:
        """One ``derived.days[]`` item, before the budget chooses full, summary or omitted."""
        result = item.get("result")
        if result is None:
            return item
        with _at("derived.days[].result"):
            mapped = _with(result, input_bytes=self.input_size)
            if "selected" in mapped:
                selected = {}
                for metric, cell in mapped["selected"].items():
                    with _at(".selected.{metric}"):
                        selected[metric] = _with(cell, evidence=self.evidence)
                mapped["selected"] = selected
            for key in ("streams", "manual_profile"):
                if key in mapped:
                    with _at(f".{key}[]"):
                        mapped[key] = [self._group(group) for group in mapped[key]]
            if mapped.get("sleep") is not None:
                with _at(".sleep"):
                    mapped["sleep"] = self._sleep(mapped["sleep"])
        return item | {"result": mapped}

    def _group(self, group: dict) -> dict:
        if "observations" not in group:
            return group
        with _at(".observations[]"):
            return self._observations(group)

    def _observations(self, group: dict) -> dict:
        return group | {
            "observations": [
                _with(
                    row,
                    record=self.record,
                    evidence_id=self.member,
                    evidence=self.evidence,
                    evidence_members=self.members,
                )
                for row in group["observations"]
            ]
        }

    def _sleep(self, sleep: dict) -> dict:
        mapped = _with(sleep, main_session_id=self.session, main_session_key=self.optional_choice)
        if "sessions" in mapped:
            with _at(".sessions[]"):
                mapped["sessions"] = [
                    _with(row, session_id=self.session, evidence=self.evidence, key=self.choice)
                    for row in mapped["sessions"]
                ]
        return mapped

    # interpretation (schema 2)

    def interpretation(self, reply: dict) -> dict:
        """A page or a structured refusal of baseline/analyze/relationship/sleep/intraday/
        sessions/physiology/longitudinal. The cursor snapshot is keyed where it is computed."""
        mapped = dict(reply)
        if "summaries" in mapped:
            with _at("summaries[]"):
                mapped["summaries"] = [self._summary(row) for row in mapped["summaries"]]
        selection = mapped.get("selected_interpretation")
        if selection is not None:
            with _at("selected_interpretation.cells[]"):
                cells = [_with(cell, evidence_digest=self.digest) for cell in selection["cells"]]
            mapped["selected_interpretation"] = selection | {"cells": cells}
        return mapped

    def _summary(self, row: dict) -> dict:
        kind = row.get("kind")
        if kind not in SUMMARY_KINDS:
            raise UnsendableForm("summary kind not in the table", "summary_kind")
        mapped = _with(row, evidence=self._frame_evidence, evidence_digest=self.digest)
        if kind == "relationship":
            with _at(".pairs[]"):
                mapped["pairs"] = self._pairs(row)
        elif kind == "session":
            # Round 3, B2: neighbours' records, also of a session the filter or page leaves out.
            mapped = _with(mapped, overlaps=self.records)
        elif kind == "selected_sleep":
            mapped = self._selected_sleep(mapped)
        return mapped

    def _selected_sleep(self, row: dict) -> dict:
        mapped = _with(
            row,
            total_evidence=self.evidence,
            main_session_id=self.session,
            main_session_key=self.optional_choice,
        )
        if "sessions" in mapped:
            with _at(".sessions[]"):
                mapped["sessions"] = [
                    _with(
                        row,
                        session_id=self.session,
                        evidence=self.evidence,
                        session_key=self.choice,
                    )
                    for row in mapped["sessions"]
                ]
        return mapped

    def _pairs(self, row: dict) -> list[dict]:
        return [
            _with(
                pair,
                x_records=self.records,
                y_records=self.records,
                x_evidence_digest=self.digest,
                y_evidence_digest=self.digest,
            )
            for pair in row["pairs"]
        ]

    def _frame_evidence(self, rows: list[dict]) -> list[dict]:
        with _at("[]"):
            return [_with(row, record=self.record) for row in rows]


# Every ``kind`` an interpretation summary can carry (interpretation_types.Summary). A kind
# not listed refuses the read rather than leave unmapped (tests/test_umay_selection_witness.py).
SUMMARY_KINDS = frozenset(
    (
        "baseline",
        "sleep",
        "selected_sleep",
        "selected_sleep_issue",
        "intraday",
        "session",
        "longitudinal",
        "physiology",
        "relationship",
    )
)


def _with(value: dict, **fields: Callable) -> dict:
    mapped = dict(value)
    for name, convert in fields.items():
        if name in mapped:
            with _at(f".{name}"):
                mapped[name] = convert(mapped[name])
    return mapped


def selection_witness(settings: Settings) -> SelectionWitness:
    """Derived once per read; refuses with ``archive_record_unavailable`` without key material."""
    return SelectionWitness(archive_evidence(settings))
