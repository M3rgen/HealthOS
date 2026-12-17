"""P12a rounds 7 and 8: Umay's device list is assembled from projected sightings.

The dashboard assembles device rows from raw sightings: source fingerprints (unkeyed hashes of
the whole stored dataSource) and host FIT device names. Umay's reply must not depend on those
hidden values through any choice of that assembly (grouping, current form, id, name order,
merges, order), nor on how a shown value happens to be stored (absent, null, blank, an object),
on the order rows are loaded in, or on two fingerprints sharing their first 12 characters.

These tests drive the real Umay ``devices`` read over synthetic sighting histories and check that
the reply is byte-identical under any change of hidden values that leaves what the reply may show
equal: the device key is replaced by a random bijection, and a second history whose raw values
differ maps to the same labels. Synthetic values only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from support.health_transfer import receipts, started, tool
from test_devices import span

from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_HEART_RATE
from app.parsers.identity import source_fingerprint
from app.services.dashboard_views import apple_devices
from app.services.dashboard_views import devices as devices_view
from app.services.dashboard_views.plugin_devices import device_group, device_names
from app.services.identities import source_chain_repository as repository
from app.services.identities.identity_decisions import DecisionRefused, check, decide_sources
from app.services.identities.identity_options import ChainEvidence, SourceDecision
from app.services.identities.source_chain_model import Chains
from app.services.interpretation import refusal
from app.services.umay import codex_health
from app.services.umay.archive_cursor import ArchiveRefusal, archive_evidence
from app.services.umay.chat_relay import run_health_tool
from app.services.umay.codex_health import read_health

# Ages that keep statuses away from the 48 h and 7 d thresholds, so two reads agree.
AGES = (timedelta(hours=1), timedelta(hours=30), timedelta(days=4), timedelta(days=40))
FIT_TYPES = (FIT_EXERCISE.name, FIT_HEART_RATE.name)
GOOGLE_TYPES = ("steps", "heart-rate")
# Ways to store a field that is not shown: every one renders as nothing.
UNSHOWN = ("absent", None, "", "   ", {"private": "example"}, 7, ["x"])
RENDERED = (
    ("device", "displayName"),
    ("device", "formFactor"),
    ("device", "manufacturer"),
    (None, "platform"),
    (None, "recordingMethod"),
)
COLLIDING = "c0111de0c0de"


@dataclass
class Form:
    """One form of a source: what a row may show (``shown``, a stored dataSource without the
    unshown fields), whether it is a FIT source, its hidden value in each variant (a private
    marker, or a FIT name's 64 hex), how each unshown field is stored in each variant, and
    whether its fingerprint shares its first 12 characters with others in a variant."""

    shown: dict
    fit: bool
    hidden: tuple[str, str]
    unshown: tuple[dict, dict] = ({}, {})
    collide: tuple[bool, bool] = (False, False)

    def source(self, variant: int) -> dict:
        found = json.loads(json.dumps(self.shown))
        if self.fit:
            found.setdefault("application", {})["packageName"] = "fit." + self.hidden[variant]
        else:
            found.setdefault("device", {})["private"] = {"marker": self.hidden[variant]}
        for (parent, name), stored in self.unshown[variant].items():
            target = found.setdefault(parent, {}) if parent else found
            if stored != "absent":
                target[name] = stored
        return found

    def fingerprint(self, variant: int) -> str:
        value = source_fingerprint(self.source(variant))
        return COLLIDING + value[12:] if self.collide[variant] else value


@dataclass
class History:
    forms: list[Form]
    # (form, data type, first age, last age, newest age or None)
    sightings: list[tuple[int, str, int, int, int | None]]
    # (data type, old form, new form): live links
    links: list[tuple[str, int, int]] = field(default_factory=list)
    # (name, model) of Apple rows; ``host_primary``: a host row leads each merge.
    apple: list[tuple[str, str | None]] = field(default_factory=list)
    host_primary: bool = False
    # Key outputs for these form indexes share their first 12 characters.
    key_collisions: tuple[int, ...] = ()
    # (data type, decision, form, form): owner decisions, chain or pair.
    decisions: list[tuple[str, str, int, int]] = field(default_factory=list)
    # (data type, old, new, (premise old, premise new)): links decided on another link.
    premised: list[tuple[str, int, int, tuple[int, int]]] = field(default_factory=list)
    # (data type, old, new): links with a refuted event.
    refuted: list[tuple[str, int, int]] = field(default_factory=list)
    # Round 12: links to or from a form with no sighting, present only in variant 1 (such a link
    # relates nothing the reply can show).
    ghost_links: list[tuple[str, int, int]] = field(default_factory=list)


class Bijection:
    """A stand-in for the installation key: ``label`` maps each input to a random, distinct
    64-hex value, so nothing but the equality of inputs carries through."""

    def __init__(self, table: dict[str, str]):
        self.table = table

    def label(self, domain: str, value: str) -> str:
        # A value both variants show alike (a look-alike name) maps the same in both.
        assert domain == "device"
        return "device-" + self.table.get(value, _digest("shown:" + value))


def _hex(rng: random.Random) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(64))


def _inputs(history: History, variant: int) -> list[str]:
    """Every value the key is applied to, per form, in one order for both variants."""
    found = []
    for form in history.forms:
        found.append("fingerprint:" + form.fingerprint(variant))
        if form.fit:
            found.append("fit." + form.hidden[variant])
    return found


def _signers(history: History, rng: random.Random) -> tuple[Bijection, Bijection]:
    first, second = _inputs(history, 0), _inputs(history, 1)
    table = {value: _hex(rng) for value in first}
    shared = _hex(rng)[:12]
    for index in history.key_collisions:
        value = "fingerprint:" + history.forms[index].fingerprint(0)
        table[value] = shared + table[value][12:]  # Distinct values, one 12-hex prefix.
    return Bijection(table), Bijection(
        {other: table[value] for value, other in zip(first, second, strict=True)}
    )


def _chains(history: History, variant: int, now: datetime, rng: random.Random) -> dict:
    order = list(history.sightings)
    rng.shuffle(order)  # Load order must not matter.
    found: dict[str, Chains] = {}
    for index, data_type, first, last, newest in order:
        form = history.forms[index]
        source = form.source(variant)
        value = span(
            source,
            now - AGES[first] - timedelta(days=1),
            now - AGES[last],
            None if newest is None else now - AGES[newest],
        )
        found.setdefault(data_type, Chains()).set_span(form.fingerprint(variant), value)

    def at(index: int) -> str:
        return history.forms[index].fingerprint(variant)

    ghosts = history.ghost_links if variant == 1 else []
    for data_type, old, new in [*history.links, *ghosts]:
        found.setdefault(data_type, Chains()).add(at(old), at(new))
    for data_type, old, new, (first, second) in history.premised:
        premise = frozenset({(at(first), at(second))})
        found.setdefault(data_type, Chains()).add(at(old), at(new), premise=premise)
    for data_type, decision, first, second in history.decisions:
        found.setdefault(data_type, Chains()).decide(decision, at(first), at(second))
    for data_type, old, new in history.refuted:
        found.setdefault(data_type, Chains()).refute([(at(old), at(new))])
    keys = list(found)
    rng.shuffle(keys)
    return {key: found[key] for key in keys}


def _apple_rows(history: History, now: datetime) -> list[dict]:
    return [
        apple_devices._device_row(
            SimpleNamespace(
                source_name=name,
                device=model,
                first_seen_at=now - timedelta(days=50),
                last_seen_at=now - timedelta(hours=2),
                last_data_at=now - timedelta(hours=2),
                channels=[],
                data_types=["steps"],
                records=3,
            )
        )
        for name, model in history.apple
    ]


def _apple_primary(candidates):
    """Each Apple row takes every host row sharing one of its names (first Apple row by key)."""
    ordered = sorted(candidates, key=lambda candidate: candidate.identity)
    taken, groups = set(), []
    for apple in (c for c in ordered if c.identity.provider == "APPLE"):
        names = device_names(apple)
        members = [
            c
            for c in ordered
            if c.identity.provider == "GOOGLE"
            and c.identity not in taken
            and device_names(c) & names
        ]
        if members:
            taken.update(c.identity for c in members)
            groups.append(device_group(apple.identity, [apple, *members]))
    return tuple(groups)


def _host_primary(candidates):
    """Each host row (first by key) takes every Apple row sharing one of its names: a FIT or
    chain row leads and several Apple copies with competing models follow."""
    ordered = sorted(candidates, key=lambda candidate: candidate.identity)
    taken, groups = set(), []
    for host in (c for c in ordered if c.identity.provider == "GOOGLE"):
        names = device_names(host)
        members = [
            c
            for c in ordered
            if c.identity.provider == "APPLE"
            and c.identity not in taken
            and device_names(c) & names
        ]
        if members:
            taken.update(c.identity for c in members)
            groups.append(device_group(host.identity, [host, *members]))
    return tuple(groups)


async def umay_devices(sessions, monkeypatch, history, variant, signer, now) -> dict:
    """The Umay ``devices`` reply for ``history`` in ``variant`` under ``signer`` (None: no
    key material, so the read refuses), through the real read with the loaded inputs
    replaced."""
    rng = random.Random(variant * 7_919 + len(history.sightings))
    loaded = _chains(history, variant, now, rng)
    apple = _apple_rows(history, now)

    async def load(_session):
        return loaded

    async def apple_rows(_session):
        return [dict(row) for row in apple]

    policy = _host_primary if history.host_primary else _apple_primary
    monkeypatch.setattr(devices_view, "load_device_chains", load)
    monkeypatch.setattr(devices_view, "apple_device_rows", apple_rows)
    monkeypatch.setattr(devices_view, "relayed_apple_devices", policy)
    monkeypatch.setattr(codex_health, "archive_evidence", _evidence(signer))
    reply = await read_health(sessions, {"action": "devices"})
    if signer is not None and "devices" in reply:
        reply.pop("checked_at")  # Every keyed device list carries it (round 13, C).
    return reply


def _evidence(signer):
    """``archive_evidence`` as the read sees it: ``signer``, or the refusal key derivation
    raises without key material."""

    def evidence(_settings):
        if signer is None:
            raise ArchiveRefusal("archive_record_unavailable")
        return signer

    return evidence


# Round 12b: without the evidence key Umay's devices read refuses with this, and nothing else.
NO_KEY = refusal("archive_record_unavailable")
# Round 13: a keyed devices read whose chains join two forms the owner decided are distinct, or
# close a cycle of live links, refuses with this, and nothing else.
INCONSISTENT = refusal("device_chains_inconsistent")


def _hidden(history: History, variant: int) -> set[str]:
    found = set()
    for form in history.forms:
        found.add(form.fingerprint(variant)[:12])
        found.add(source_fingerprint(form.source(variant))[:12])
        if form.fit:
            found.add(form.hidden[variant])
    found.add("private")
    return found


def _ids(reply: dict) -> list[str]:
    return [row["id"] for row in reply["devices"] if row.get("id") is not None]


async def assert_invariant(sessions, monkeypatch, history, seed):
    """Byte-identical replies for both variants under a key bijection; no hidden value of either
    variant appears in either reply; ids are distinct. Without key material both variants are
    the same value-free refusal (round 12b)."""
    # Not the generator's seed: the key's outputs must not coincide with generated hidden values.
    signers = _signers(history, random.Random(f"key material {seed}"))
    now = datetime.now(UTC).replace(microsecond=0)
    replies = [
        await umay_devices(sessions, monkeypatch, history, variant, signer, now)
        for variant, signer in enumerate(signers)
    ]
    texts = [json.dumps(reply, ensure_ascii=False) for reply in replies]
    assert texts[0] == texts[1], seed
    for text in texts:
        for value in _hidden(history, 0) | _hidden(history, 1):
            assert value not in text, value
    if replies[0] != INCONSISTENT:
        assert len(_ids(replies[0])) == len(set(_ids(replies[0])))
    for variant in (0, 1):
        assert await umay_devices(sessions, monkeypatch, history, variant, None, now) == NO_KEY
    return replies


def _google(name, form_factor=None, platform="FITBIT", package="com.example.band"):
    device = {"formFactor": form_factor} if form_factor else {}
    if name is not None:
        device["displayName"] = name
    shown = {"platform": platform, "recordingMethod": "AUTOMATIC", "device": device}
    if package is not None:
        shown["application"] = {"packageName": package}
    return shown


def _fit(name=None, platform="GARMIN", form_factor=None):
    device = {"manufacturer": "Garmin"}
    if name is not None:
        device["displayName"] = name
    if form_factor:
        device["formFactor"] = form_factor
    return {"platform": platform, "recordingMethod": "AUTOMATIC", "device": device}


def _pair(low: str, high: str) -> tuple[str, str]:
    return low, high


EXERCISE = FIT_EXERCISE.name


def reviewer_current_name(marker: int = 0) -> History:
    """Round 7, first input: Old -> Ring in steps and Old -> Watch in heart rate, both terminal
    forms equally fresh; only their private markers differ between the variants."""
    forms = [
        Form(_google("Old Band"), False, _pair("x", "x")),
        Form(_google("Ring", "RING"), False, _pair(f"0.{marker}", f"1.{marker}")),
        Form(_google("Watch", "WATCH"), False, _pair(f"1.{marker}", f"0.{marker}")),
    ]
    sightings = [
        (0, "steps", 3, 3, 3),
        (1, "steps", 2, 0, 0),
        (0, "heart-rate", 3, 3, 3),
        (2, "heart-rate", 2, 0, 0),
    ]
    links = [("steps", 0, 1), ("heart-rate", 0, 2)]
    return History(forms, sightings, links)


def reviewer_history_order() -> History:
    """Round 7, second input: a linked FIT history whose public name ``fit.8`` sorts between
    the raw FIT names ``fit.`` + 64 zeros and ``fit.`` + 64 f's."""
    forms = [
        Form(_fit(), True, _pair("0" * 64, "f" * 64)),
        Form(_fit("fit.8"), True, _pair("1" * 64, "2" * 64)),
        Form(_fit("Garmin FIT"), True, _pair("3" * 64, "4" * 64)),
    ]
    sightings = [(0, EXERCISE, 3, 3, 3), (1, EXERCISE, 2, 2, 2), (2, EXERCISE, 1, 0, 0)]
    return History(forms, sightings, [(EXERCISE, 0, 1), (EXERCISE, 1, 2)])


def reviewer_linked_id() -> History:
    """Round 7, third input: two linked fingerprints; which one is smaller unkeyed is swapped
    between the variants (markers searched so that it is)."""

    def forms_for(markers):
        one, two, three, four = markers
        return [
            Form(_google("Band"), False, _pair(one, two)),
            Form(_google("Band Two"), False, _pair(three, four)),
        ]

    def smaller(forms, variant):
        return forms[0].fingerprint(variant) < forms[1].fingerprint(variant)

    forms = next(
        found
        for n in range(1_000)
        if smaller(found := forms_for(tuple(f"m{n}{k}" for k in range(4))), 0)
        and not smaller(found, 1)
    )
    sightings = [(0, "steps", 3, 2, 2), (1, "steps", 2, 0, 0)]
    return History(forms, sightings, [("steps", 0, 1)])


def round6_tied_fit() -> History:
    """Round 6 input: two FIT sightings with equal status, time and platform, no display name
    and distinct form factors; their hidden names are exchanged between the variants."""
    forms = [
        Form(_fit(platform="FIT", form_factor="WATCH"), True, _pair("5" * 64, "6" * 64)),
        Form(_fit(platform="FIT", form_factor="RING"), True, _pair("6" * 64, "5" * 64)),
    ]
    return History(forms, [(0, EXERCISE, 2, 0, 0), (1, EXERCISE, 2, 0, 0)])


def round8_stored_method_shapes() -> History:
    """Round 8, B: two same-time Band sightings; in one variant both omit ``recordingMethod``,
    in the other one stores null and one an empty string. Both render alike."""
    shown = {"platform": "FITBIT", "device": {"displayName": "Band"}}
    forms = [
        Form(shown, False, _pair("a", "b"), ({}, {(None, "recordingMethod"): None})),
        Form(shown, False, _pair("c", "d"), ({}, {(None, "recordingMethod"): ""})),
    ]
    return History(forms, [(0, "steps", 2, 0, 0), (1, "steps", 2, 0, 0)])


def round8_nested_fallback() -> History:
    """Round 8, C: a source showing nothing but a ``recordingMethod`` stored as an object (and,
    in the other variant, as a list); the fallback name must not stringify it."""
    forms = [
        Form(
            {},
            False,
            _pair("e", "f"),
            (
                {(None, "recordingMethod"): {"private": "example"}},
                {(None, "recordingMethod"): ["example"]},
            ),
        )
    ]
    return History(forms, [(0, "steps", 2, 0, 0)])


def round8_prefix_collision() -> History:
    """Round 8, D: a Ring and a Watch in one data type whose full fingerprints share their
    first 12 characters in one variant; and keyed values sharing theirs in both."""
    forms = [
        Form(_google("Ring", "RING"), False, _pair("g", "h"), collide=(False, True)),
        Form(_google("Watch", "WATCH"), False, _pair("i", "j"), collide=(False, True)),
        Form(_fit("Garmin FIT"), True, _pair("7" * 64, "8" * 64), collide=(False, True)),
    ]
    sightings = [(0, "steps", 2, 0, 0), (1, "steps", 2, 0, 0), (2, EXERCISE, 2, 0, 0)]
    return History(forms, sightings, key_collisions=(0, 1, 2))


def round8_fit_primary() -> History:
    """Round 8: a FIT host row leads a merge with two Apple copies whose models compete."""
    forms = [
        Form(_fit("Garmin FIT"), True, _pair("9" * 64, "a" * 64)),
        Form(_fit("FIT dosyası", platform="FIT"), True, _pair("b" * 64, "c" * 64)),
    ]
    sightings = [(0, EXERCISE, 3, 2, 2), (1, EXERCISE, 2, 0, 0)]
    apple = [("Garmin FIT", "Model B"), ("FIT dosyası", "Model A")]
    return History(forms, sightings, [(EXERCISE, 0, 1)], apple, host_primary=True)


FIXED = {
    "current_name": reviewer_current_name,
    "history_order": reviewer_history_order,
    "linked_id": reviewer_linked_id,
    "round6_tied_fit": round6_tied_fit,
    "stored_method_shapes": round8_stored_method_shapes,
    "nested_fallback": round8_nested_fallback,
    "prefix_collision": round8_prefix_collision,
    "fit_primary": round8_fit_primary,
    "fallback_name": lambda: round12_fallback_name("package"),
    "keyed_ghost": lambda: round12_keyed_ghost(),
    # Round 13 (review P12A10, C): the round 9 and 11 inputs, with the keyed inputs they had on
    # dev (their keyless twin swaps and hidden links went with the keyless read in round 12b).
    "hidden_reinstall": lambda: reviewer_hidden_reinstall(False),
    "twin_distinct": lambda: reviewer_twin_relation("distinct"),
    "twin_reject": lambda: reviewer_twin_relation("reject"),
    "twin_premise": lambda: reviewer_twin_relation("premise"),
    "twin_conflict": lambda: twin_relations("conflict"),
    "twin_premise_chain": lambda: twin_relations("premise_chain"),
    "twin_other_data_type": lambda: twin_relations("other_data_type"),
}

UUID_TAIL = "-4E5F-6071-8293-A4B5C6D7E8F9"
# Round 12, finding 1: per fallback, a source without a display name and the display name that
# equals its fallback (what the row would be named anyway).
FALLBACKS = {
    "package": (
        {"platform": "FITBIT", "recordingMethod": "AUTOMATIC"},
        "com.example.band",
    ),
    "platform": ({"platform": "FITBIT", "recordingMethod": "AUTOMATIC"}, "FITBIT"),
    "recording_method": ({"recordingMethod": "AUTOMATIC"}, "AUTOMATIC"),
    "fixed_fallback": ({}, "(empty dataSource)"),
    "withheld_fit_name": (
        {"platform": "FITBIT", "application": {"packageName": "com.example.band"}},
        "com.example.band",
    ),
}


def round12_fallback_name(case: str) -> History:
    """Round 12, finding 1 (the reviewer's input is ``package``): two same-time steps
    sightings that differ only in a hidden value; neither stores a display name in variant 0,
    and in variant 1 the second stores the one its fallback gives (``withheld_fit_name``: the
    first's display name is a FIT device name, sent as its label). With a key both variants
    show the same two rows; without one the read refuses (round 12b)."""
    base, name = FALLBACKS[case]
    shown = [json.loads(json.dumps(base)) for _ in range(2)]
    if case == "package":
        for index, source in enumerate(shown):
            package = f"com.example.band.{index + 1}A1B2C3D{UUID_TAIL}"
            source["application"] = {"packageName": package}
    if case == "withheld_fit_name":
        shown[0]["device"] = {"displayName": "fit." + "e" * 64}
    stored = ({}, {("device", "displayName"): name})
    forms = [Form(shown[0], False, ("a", "a")), Form(shown[1], False, ("t", "t"), stored)]
    return History(forms, [(0, "steps", 2, 0, 0), (1, "steps", 2, 0, 0)])


def round12_keyed_ghost(fresher: str = "old") -> History:
    """Round 12, finding 2 (the reviewer's input): Old Band -> Band -> Ghost in steps, Ghost
    never sighted; Old Band re-fetched more recently than Band (``fresher="old"``) or not. The
    link to Ghost exists only in variant 1."""
    forms = [
        Form(_google("Old Band"), False, ("b", "b")),
        Form(_google("Band"), False, ("a", "a")),
        Form(_google("Ghost Band"), False, ("g", "g")),
    ]
    ages = ((3, 0, 0), (2, 1, 1)) if fresher == "old" else ((3, 1, 1), (2, 0, 0))
    sightings = [(index, "steps", *age) for index, age in enumerate(ages)]
    return History(forms, sightings, [("steps", 0, 1)], ghost_links=[("steps", 1, 2)])


def twin_relations(case: str) -> History:
    """Round 11, own adversarial inputs, kept with their keyed inputs: A and T ("Band", two
    install suffixes), B "Band Two", C "Band Three", D "Band Four". ``conflict``: A -> B and
    T -> B, ``link`` on one and ``reject`` on the other, A -> B refuted; ``premise_chain``: A -> B
    live, T -> B refuted, B -> C decided on A -> B and C -> D on B -> C; ``other_data_type``: T is
    sighted only in heart-rate and the steps ``reject`` names A."""
    base = reviewer_twin_relation("distinct")
    forms = [*base.forms, Form(_google("Band Four"), False, ("d", "d"))]
    if case == "conflict":
        return History(
            forms[:3],
            base.sightings,
            [("steps", 0, 2), ("steps", 1, 2)],
            decisions=[("steps", "link", 0, 2), ("steps", "reject", 1, 2)],
            refuted=[("steps", 0, 2)],
        )
    if case == "premise_chain":
        return History(
            forms,
            [*base.sightings, (3, "steps", 2, 1, 1), (4, "steps", 1, 0, 0)],
            [("steps", 0, 2), ("steps", 1, 2)],
            premised=[("steps", 2, 3, (0, 2)), ("steps", 3, 4, (2, 3))],
            refuted=[("steps", 1, 2)],
        )
    sightings = [(0, "steps", 3, 2, 2), (1, "heart-rate", 3, 2, 2), (2, "steps", 2, 0, 0)]
    return History(forms[:3], sightings, [("steps", 0, 2)], decisions=[("steps", "reject", 0, 2)])


def reviewer_twin_relation(case: str) -> History:
    """Round 11, B1 (the reviewer's three inputs), kept with their keyed inputs: A and T are
    "Band" with two per-install package suffixes, B is "Band Two", C "Band Three"; A -> B is
    live. The owner's ``distinct`` or ``reject`` names (A, B); or A -> B and T -> B are links,
    T -> B rejected, and B -> C was decided on A -> B."""
    suffix = "-4E5F-6071-8293-A4B5C6D7E8F9"
    forms = [
        Form(_google("Band", package="com.example.band.1A1B2C3D" + suffix), False, ("a", "a")),
        Form(_google("Band", package="com.example.band.2A1B2C3D" + suffix), False, ("t", "t")),
        Form(_google("Band Two"), False, ("b", "b")),
        Form(_google("Band Three"), False, ("c", "c")),
    ]
    sightings = [(0, "steps", 3, 2, 2), (1, "steps", 3, 2, 2), (2, "steps", 2, 0, 0)]
    if case != "premise":
        return History(forms, sightings, [("steps", 0, 2)], decisions=[("steps", case, 0, 2)])
    return History(
        forms,
        [*sightings, (3, "steps", 1, 0, 0)],
        [("steps", 0, 2), ("steps", 1, 2)],
        decisions=[("steps", "reject", 1, 2)],
        premised=[("steps", 2, 3, (0, 2))],
    )


def reviewer_hidden_reinstall(with_link: bool) -> History:
    """Round 9, D1 (the reviewer's input), kept with its keyed input: B "Old Band" re-fetched an
    hour ago, A and X "Band" with two per-install package suffixes seen 30 hours ago; B -> A
    live, and A -> X live when ``with_link``."""
    suffix = "-4E5F-6071-8293-A4B5C6D7E8F9"
    forms = [
        Form(_google("Old Band", package="com.example.band.0A1B2C3D" + suffix), False, ("b", "b")),
        Form(_google("Band", package="com.example.band.1A1B2C3D" + suffix), False, ("a", "a")),
        Form(_google("Band", package="com.example.band.2A1B2C3D" + suffix), False, ("x", "x")),
    ]
    sightings = [(0, "steps", 3, 0, 0), (1, "steps", 3, 1, 1), (2, "steps", 3, 1, 1)]
    links = [("steps", 0, 1), *([("steps", 1, 2)] if with_link else [])]
    return History(forms, sightings, links)


def _unshown(rng: random.Random, shown: dict) -> dict:
    """A random way to store each rendered field this form does not show."""
    found = {}
    for parent, name in RENDERED:
        holder = shown.get(parent, {}) if parent else shown
        if name not in holder:
            found[(parent, name)] = rng.choice(UNSHOWN)
    return found


NAMES = ["Band", "Watch", "Ring", "Garmin FIT", "FIT dosyası", None]


def _random_form(rng: random.Random, fit: bool, twin_of: Form | None) -> Form:
    """One form; a copy of ``twin_of``'s shown fields when given (two forms that look the
    same within one device)."""
    if twin_of is not None:
        shown = json.loads(json.dumps(twin_of.shown))
    elif fit:
        shown = _fit(rng.choice(NAMES), rng.choice(["GARMIN", "FIT"]), rng.choice([None, "RING"]))
    else:
        platform, package = rng.choice(["FITBIT", "HEALTH_KIT"]), rng.choice(["com.x.band", None])
        shown = _google(rng.choice(NAMES), rng.choice([None, "WATCH"]), platform, package)
        if rng.random() < 0.3:
            del shown["recordingMethod"]
    if fit:
        hidden = _pair(_hex(rng), _hex(rng))
    else:
        hidden = _pair(str(rng.randrange(40)), str(rng.randrange(40)))
    unshown = (_unshown(rng, shown), _unshown(rng, shown))
    return Form(shown, fit, hidden, unshown, (rng.random() < 0.2, rng.random() < 0.3))


@dataclass
class _Links:
    links: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    premised: list = field(default_factory=list)


def _random_links(rng, forms, members, sightings, found: _Links) -> None:
    """Links among one device's forms: consecutive, forks, cycles back, self-links, owner
    decisions, one premise."""
    seen = {i: {d for j, d, *_ in sightings if j == i} for i in members}
    for old in members:
        for new in members:
            shared = sorted(seen[old] & seen[new])
            if not shared:
                continue
            data_type, roll = rng.choice(shared), rng.random()
            if roll < {True: 0.1, False: 0.6 if old < new else 0.15}[old == new]:
                found.links.append((data_type, old, new))
            if old != new and rng.random() < 0.15:
                decision = rng.choice(["reject", "confirm", "link", "distinct", "not-distinct"])
                found.decisions.append((data_type, decision, old, new))
            twins = forms[old].shown == forms[new].shown and forms[old].fit == forms[new].fit
            if old < new and twins:
                rng.random()  # Drawn so the 80 histories stay as they were (round 12b, 13).
    own = [link for link in found.links if link[1] in members and link[1] != link[2]]
    if len(own) > 1 and rng.random() < 0.5:
        (data_type, old, new), other = rng.sample(own, 2)
        found.premised.append((data_type, new, old, (other[1], other[2])))


def random_history(rng: random.Random) -> History:
    """Devices of one to three forms (renames, form factors added, missing names, two forms that
    look the same), FIT and Google-chain sources, links in some data types (forks, cycles,
    self-links, links to forms with no sighting, owner decisions, premises), many freshness and
    name ties, unshown fields stored in every equivalent way, 12-character fingerprint and key
    collisions, Apple rows that nest host rows or follow a host primary with competing models,
    and links to a form with no sighting present in variant 1 only."""
    forms: list[Form] = []
    sightings: list = []
    found = _Links()
    for _ in range(rng.randrange(2, 7)):
        fit = rng.random() < 0.4
        start = len(forms)
        for _ in range(rng.randrange(1, 4)):
            twin = forms[-1] if forms[start:] and rng.random() < 0.25 else None
            forms.append(_random_form(rng, fit, twin))
        members = list(range(start, len(forms)))
        for index in members:
            for data_type in rng.sample(FIT_TYPES if fit else GOOGLE_TYPES, rng.randrange(1, 3)):
                first = rng.randrange(len(AGES))
                last = rng.randrange(first + 1)
                sightings.append((index, data_type, first, last, rng.choice([None, last])))
        _random_links(rng, forms, members, sightings, found)
    # Forms with no sighting in any data type, reached by live links.
    sighted = sorted({i for i, *_ in sightings})
    ghost_links: list[tuple[str, int, int]] = []
    for _ in range(rng.randrange(0, 3)):
        ghost = len(forms)
        forms.append(Form(_google(rng.choice(NAMES)), False, _pair(f"g{ghost}", f"h{ghost}")))
        source = rng.choice(sighted)
        data_type = next(d for i, d, *_ in sightings if i == source)
        (ghost_links if rng.random() < 0.5 else found.links).append((data_type, source, ghost))
    # Hidden values must be distinct within a variant (they are source identities).
    for variant in (0, 1):
        if len({f.fingerprint(variant) for f in forms}) != len(forms):
            return random_history(rng)
    pool = sorted({n for n in NAMES if n is not None})
    host_primary = rng.random() < 0.5
    models = ["Model A", "Model B", "Model C"] if host_primary else ["Model A", None, None]
    rng.shuffle(models)  # Competing non-null models on the copies that follow a host primary.
    apple = list(zip(rng.sample(pool, 3), models, strict=True))
    collisions = tuple(i for i in range(len(forms)) if rng.random() < 0.3)
    history = History(
        forms,
        sightings,
        found.links,
        apple,
        host_primary,
        collisions,
        found.decisions,
        found.premised,
        ghost_links=ghost_links,
    )
    # Round 11 draws from its own generator, so the earlier fields of each history stay as they
    # were (the same 80 histories, extended).
    _add_twin_relations(random.Random(rng.getrandbits(64)), history)
    # Round 12 likewise: the same histories, extended once more.
    _add_round12_pairs(random.Random(rng.getrandbits(64)), history)
    return history


PAIR_DECISIONS = ("distinct", "not-distinct")
CHAIN_DECISIONS = ("reject", "confirm", "link")


def _add_round12_pairs(rng: random.Random, history: History) -> None:
    """Round 12 (finding 4), kept for the keyed comparison in round 12b: a display name equal
    to its fallback (the package, else the platform) stored in one variant only; later,
    different decisions on a twin's stored pair (both variants); and links to or from a form
    with no sighting in variant 1 only."""
    sighted = {index for index, *_ in history.sightings}
    for index, form in enumerate(history.forms):
        if form.fit or index not in sighted or "displayName" in form.shown.get("device", {}):
            continue
        if rng.random() < 0.8:
            package = form.shown.get("application", {}).get("packageName")
            fallback = package or form.shown["platform"]
            unshown = [dict(stored) for stored in form.unshown]
            unshown[rng.randrange(2)][("device", "displayName")] = fallback
            form.unshown = (unshown[0], unshown[1])
    twins = {i for members in _twin_classes(history) for i in members}
    for data_type, decision, old, new in list(history.decisions):
        if twins & {old, new} and rng.random() < 0.6:
            # A later, different decision of the same kind on the same stored pair.
            kinds = PAIR_DECISIONS if decision in PAIR_DECISIONS else CHAIN_DECISIONS
            later = rng.choice([kind for kind in kinds if kind != decision])
            history.decisions.append((data_type, later, old, new))
    for ghost in (i for i in range(len(history.forms)) if i not in sighted):
        if rng.random() < 0.5:
            source, data_type, *_ = rng.choice(history.sightings)
            pair = (source, ghost) if rng.random() < 0.5 else (ghost, source)
            history.ghost_links.append((data_type, *pair))


def _twin_classes(history: History) -> list[list[int]]:
    """Forms that render alike (both sighted or both unsighted), in classes of two or more."""
    sighted = {index for index, *_ in history.sightings}
    classes: dict[object, list[int]] = {}
    for index, form in enumerate(history.forms):
        shown = (json.dumps(form.shown, sort_keys=True), form.fit)
        classes.setdefault(shown if index in sighted else "no sighting", []).append(index)
    return [members for members in classes.values() if len(members) > 1]


def _add_twin_relations(rng: random.Random, history: History) -> None:
    """Round 11 (B1): refutations, and more decisions and premises on links that touch a twin.
    (Its keyless-only twin permutations and parallel links were removed in round 12b.)"""
    classes = _twin_classes(history)
    twin = {i: members for members in classes for i in members}
    history.refuted = [link for link in history.links if link[1] != link[2] and rng.random() < 0.15]
    # More decisions and premises on links that touch a twin (the relations B1 is about).
    touching = [link for link in history.links if link[1] != link[2] and twin.keys() & link[1:]]
    for data_type, old, new in touching:
        if rng.random() < 0.4:
            decision = rng.choice(["reject", "confirm", "link", "distinct", "not-distinct"])
            history.decisions.append((data_type, decision, old, new))
        others = [link for link in history.links if link[0] == data_type and link[1] != link[2]]
        other = rng.choice(others)
        if other[1:] != (old, new) and rng.random() < 0.3:
            history.premised.append((data_type, other[1], other[2], (old, new)))


@pytest.mark.parametrize("case", sorted(FIXED))
async def test_reviewer_inputs_leave_the_umay_devices_reply_unchanged(sessions, monkeypatch, case):
    history = FIXED[case]()
    replies = await assert_invariant(sessions, monkeypatch, history, seed=7)
    if case == "current_name":
        # The tie used to fall to the order of a set of raw fingerprints: try several markers.
        for marker in range(1, 12):
            await assert_invariant(sessions, monkeypatch, reviewer_current_name(marker), marker)
    if case == "nested_fallback":
        (row,) = replies[0]["devices"]
        assert row["recording_method"] is None and row["name"] == "(empty dataSource)"
    if case == "fit_primary":
        (row,) = (r for r in replies[0]["devices"] if r.get("reports"))
        assert row["reports"][0]["platform"] in ("GARMIN", "FIT")
        assert len(row["reports"]) == 3 and row["model"] in ("Model A", "Model B")
    rows = sorted((row["name"], row["previous_names"]) for row in replies[0]["devices"])
    if case == "fallback_name":
        # With a key: the same two rows, whether or not a display name was supplied.
        assert rows == [("com.example.band", [])] * 2
    if case == "keyed_ghost":
        assert rows == [("Band", ["Old Band"])]


@pytest.mark.parametrize("seed", range(80))
async def test_umay_devices_reply_ignores_every_hidden_value(sessions, monkeypatch, seed):
    """Property: for random sighting histories, relabelling raw fingerprints and FIT names
    (any key bijection that keeps the labels' equality pattern, including forced 12-character
    collisions), storing unshown fields differently, changing private members and the load
    order never changes the Umay reply; without key material the read refuses (round 12b)."""
    history = random_history(random.Random(seed))
    replies = await assert_invariant(sessions, monkeypatch, history, seed)
    # Which histories refuse is fixed here, not left to the code under test (round 14).
    assert (replies[0] == INCONSISTENT) is (seed in INCONSISTENT_SEEDS), seed
    if replies[0] == INCONSISTENT:
        # Round 13: the history joins forms the owner decided are distinct, or cycles; the
        # refusal is the same in both variants. Its consistent part must still be a list.
        replies = await assert_invariant(sessions, monkeypatch, _consistent(history), seed)
        assert "devices" in replies[0]


# Round 14 (P12A11): the generated histories whose projected devices join a pair the owner
# decided distinct or hold a cycle of live links (24 of 80; the reviewer's independent graph
# check counted 24 as well). They refuse; every other seed gives a list.
INCONSISTENT_SEEDS = frozenset(
    {6, 7, 8, 12, 15, 16, 18, 20, 24, 25, 26, 27, 29, 30, 33, 35, 48, 52, 53, 54, 57, 62, 63, 72}
)


def _consistent(history: History) -> History:
    """``history`` without what can make a device inconsistent: no ``distinct`` decision and no
    link (plain, premised or to a form with no sighting) from a later form to an earlier one,
    so the live links of all data types together never close a cycle."""
    forward = [link for link in history.links if link[1] <= link[2]]
    return replace(
        history,
        links=forward,
        decisions=[d for d in history.decisions if d[1] != "distinct"],
        premised=[p for p in history.premised if p[1] <= p[2]],
        refuted=[link for link in history.refuted if link in forward],
        ghost_links=[link for link in history.ghost_links if link[1] <= link[2]],
    )


async def dashboard_devices(sessions, monkeypatch, history, now) -> list[dict]:
    """The dashboard's rows for variant 0 of ``history`` with the same inputs (raw assembly)."""
    await umay_devices(sessions, monkeypatch, history, 0, None, now)  # Installs the inputs.
    async with sessions() as session:
        return [dict(row) for row in (await devices_view.device_report(session))["devices"]]


def keyed(signer: Bijection, fingerprint: str) -> str:
    return signer.label("device", "fingerprint:" + fingerprint).removeprefix("device-")[:12]


async def test_rows_without_hidden_values_stay_verbatim_and_chain_rows_differ_only_in_ids(
    sessions, monkeypatch
):
    """Kept from rounds 4 and 5, revised in round 8: an Apple (plugin) row comes back as the
    dashboard has it; a single-form Google row differs only by its keyed id and fingerprints
    (keyed from the full fingerprint); a host FIT device's names go out as keyed labels, sorted
    as labels; a host package that merely has the FIT device-name form is labelled too (fail
    closed: spelling or provenance suffices); no raw value appears."""
    look_alike = "garmin.fit." + "9" * 64
    forms = [
        Form(_google("Synthetic Band", "WATCH"), False, _pair("p", "q")),
        Form(_google(None, platform="FITBIT", package=look_alike), False, _pair("r", "s")),
        Form(_fit(), True, _pair("0" * 64, "1" * 64)),
        Form(_fit("Garmin FIT"), True, _pair("2" * 64, "3" * 64)),
    ]
    sightings = [
        (0, "steps", 2, 0, 0),
        (1, "steps", 3, 1, 1),
        (2, EXERCISE, 3, 3, 3),
        (3, EXERCISE, 2, 1, 1),
    ]
    history = History(forms, sightings, [(EXERCISE, 2, 3)], [("Unrelated Phone", None)])
    now = datetime.now(UTC).replace(microsecond=0)
    dashboard = await dashboard_devices(sessions, monkeypatch, history, now)
    signer, _ = _signers(history, random.Random(3))
    reply = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    by_name = {row["name"]: row for row in reply}
    shown = {row["name"]: row for row in dashboard}
    assert by_name["Unrelated Phone"] == shown["Unrelated Phone"]
    band = shown["Synthetic Band"]
    band_id = keyed(signer, forms[0].fingerprint(0))
    assert by_name["Synthetic Band"] == band | {"id": band_id, "fingerprints": [band_id]}
    look_label = signer.label("device", look_alike)
    look_id = keyed(signer, forms[1].fingerprint(0))
    # Labelled, not sent as stored (name and application); the dashboard keeps its own; every
    # other field of the row is the dashboard's.
    assert shown[look_alike]["application"] == look_alike
    assert by_name[look_label] == shown[look_alike] | {
        "id": look_id,
        "fingerprints": [look_id],
        "name": look_label,
        "application": look_label,
    }
    fit = by_name["Garmin FIT"]
    label = signer.label("device", "fit." + "2" * 64)
    old_label = signer.label("device", "fit." + "0" * 64)
    assert fit["application"] == label
    assert fit["previous_names"] == [old_label]
    prints = sorted(keyed(signer, forms[i].fingerprint(0)) for i in (2, 3))
    assert fit["fingerprints"] == prints and fit["id"] == prints[0]
    text = json.dumps(reply)
    for value in (*_hidden(history, 0), "fit." + "0" * 64, "fit." + "2" * 64, look_alike):
        assert value not in text


async def test_nested_host_copies_carry_the_projection(sessions, monkeypatch):
    """Kept from round 4: a plugin (Apple) row that nests host rows carries them projected: a
    FIT copy's name as its label, chain copies' ids keyed, the plugin row itself as the
    dashboard has it. Without key material the read refuses (round 12b)."""
    forms = [
        Form(_fit("Garmin FIT"), True, _pair("7" * 64, "8" * 64)),
        Form(_google("Garmin FIT", platform="HEALTH_KIT"), False, _pair("t", "u")),
    ]
    history = History(
        forms, [(0, EXERCISE, 2, 0, 0), (1, "steps", 2, 1, 1)], apple=[("Garmin FIT", None)]
    )
    now = datetime.now(UTC).replace(microsecond=0)
    dashboard = await dashboard_devices(sessions, monkeypatch, history, now)
    signer = _signers(history, random.Random(5))[0]
    assert await umay_devices(sessions, monkeypatch, history, 0, None, now) == NO_KEY
    (merged,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    (shown,) = dashboard
    assert [copy["provider"] for copy in merged["reports"]] == ["APPLE", "GOOGLE", "GOOGLE"]
    assert merged["reports"][0] == shown["reports"][0]
    assert {k: v for k, v in merged.items() if k not in ("reports", "model")} == {
        k: v for k, v in shown.items() if k not in ("reports", "model")
    }
    copies = merged["reports"][1:]
    fit = next(copy for copy in copies if copy["platform"] == "GARMIN")
    assert fit["application"] == signer.label("device", "fit." + "7" * 64)
    assert all(len(copy["id"]) == 12 and copy["fingerprints"] == [copy["id"]] for copy in copies)
    text = json.dumps(merged)
    for value in _hidden(history, 0):
        assert value not in text


async def test_umay_and_the_dashboard_share_one_package_normalisation(sessions, monkeypatch):
    """Round 8, non-blocking: a package with two per-install suffixes loses exactly one, the
    same in Umay as on the dashboard (whose result is unchanged)."""
    first = "0A1B2C3D-4E5F-6071-8293-A4B5C6D7E8F9"
    second = "1B2C3D4E-5F60-7182-93A4-B5C6D7E8F9A0"
    package = f"com.example.health.{first}.{second}"
    forms = [Form(_google(None, package=package), False, _pair("v", "w"))]
    history = History(forms, [(0, "steps", 2, 0, 0)])
    now = datetime.now(UTC).replace(microsecond=0)
    (dashboard,) = await dashboard_devices(sessions, monkeypatch, history, now)
    signer, _ = _signers(history, random.Random(4))
    (umay,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    assert dashboard["application"] == f"com.example.health.{first}"
    assert (umay["application"], umay["name"]) == (dashboard["application"], dashboard["name"])


def test_display_ids_tell_colliding_prefixes_apart_in_any_order():
    """Round 8, D: two devices whose smallest fingerprints share 12 characters get the shortest
    longer prefixes that tell them apart, whatever order they come in."""
    from app.services.dashboard_views.devices import _display_ids

    values = [COLLIDING + "a" * 52, COLLIDING + "ab" + "0" * 50, "f" * 64]
    expected = {values[0]: COLLIDING + "aa", values[1]: COLLIDING + "ab", values[2]: "f" * 12}
    for _ in range(6):
        random.shuffle(values)
        assert _display_ids(values) == expected


def test_display_ids_share_one_width_within_a_tied_prefix():
    """Round 12, finding 5 (documented, not changed): every device whose first 12 characters
    agree with another's shows the same, shortest width at which all of them differ. With
    ``a0``, ``b1`` and ``b2`` after the common 12, all three show 14, though ``a0`` alone would
    need 13; devices that share their first 12 with no other show 12."""
    from app.services.dashboard_views.devices import _display_ids

    values = [COLLIDING + tail + "0" * 50 for tail in ("a0", "b1", "b2")] + ["f" * 64]
    found = _display_ids(values)
    assert [found[value] for value in values] == [v[:14] for v in values[:3]] + ["f" * 12]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.mark.parametrize("case", ["provenance_only", "form_only"])
async def test_a_fit_name_is_labelled_by_provenance_or_by_its_form(sessions, monkeypatch, case):
    """Round 8, A (fail closed): a host source sighted in a FIT data type has its package
    labelled whatever its form, and a host value of the FIT device-name form is labelled whatever
    the source's provenance; neither is ever sent as stored. Without key material the read
    refuses (round 12b)."""
    from app.core.fit import FIT_EXERCISE

    if case == "provenance_only":
        package, data_type = "garmin.fit.serial-example-4243", FIT_EXERCISE.name
    else:
        package, data_type = "fit." + "d" * 64, "steps"
    shown = {"platform": "GARMIN", "device": {"displayName": "Garmin FIT"}}
    shown["application"] = {"packageName": package}
    forms = [Form(shown, False, _pair("k", "l"))]
    history = History(forms, [(0, data_type, 2, 0, 0)])
    now = datetime.now(UTC).replace(microsecond=0)
    signer, _ = _signers(history, random.Random(2))
    (row,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    assert row["application"] == signer.label("device", package)
    assert package not in json.dumps(row)
    assert await umay_devices(sessions, monkeypatch, history, 0, None, now) == NO_KEY


@pytest.mark.parametrize("stored", UNSHOWN[1:], ids=lambda value: json.dumps(value))
@pytest.mark.parametrize("field", RENDERED, ids=lambda pair: pair[1])
async def test_a_field_renders_alike_however_it_is_stored(sessions, monkeypatch, field, stored):
    """Round 8, C (and B's stored-shape half): a field stored as null, blank, an object, a
    number or a list renders exactly as an absent one: one normalisation step admits nonblank
    strings only, before any name, label or node is built; nothing stored there is stringified."""
    shown = {"platform": "FITBIT", "recordingMethod": "AUTOMATIC", "device": {}}
    parent, name = field
    holder = shown[parent] if parent else shown
    holder.pop(name, None)
    if field != ("device", "displayName"):
        shown["device"]["displayName"] = "Band"
    forms = [Form(shown, False, _pair("m", "n"), ({}, {field: stored}))]
    history = History(forms, [(0, "steps", 2, 0, 0)])
    replies = await assert_invariant(sessions, monkeypatch, history, seed=11)
    text = json.dumps(replies[0])
    assert "private" not in text and "example" not in text


async def test_a_source_showing_nothing_gets_the_fixed_fallback_name(sessions, monkeypatch):
    """Round 8, C: with only ``recordingMethod={"private": "example"}`` stored, the row shows no
    method and the fixed fallback name, never the stringified object."""
    forms = [Form({}, False, _pair("e", "f"), ({(None, "recordingMethod"): {"private": "x"}},) * 2)]
    history = History(forms, [(0, "steps", 2, 0, 0)])
    now = datetime.now(UTC).replace(microsecond=0)
    signer, _ = _signers(history, random.Random(9))
    (row,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    assert (row["name"], row["recording_method"]) == ("(empty dataSource)", None)
    assert "private" not in json.dumps(row)


@pytest.mark.parametrize("fresher", ["band", "old"])
async def test_a_live_link_to_an_unsighted_form_keeps_both_reads_working(
    sessions, monkeypatch, fresher
):
    """Round 9, N1: B -> A -> Ghost, where Ghost has no sighting in any data type. The dashboard
    and Umay both answer, one device each, instead of failing on the missing form. Round 12,
    finding 2: Umay ignores the link to Ghost, so re-fetching Old Band more recently than Band
    (``fresher="old"``) cannot reverse the rename, and Ghost's fingerprint is not sent. Owner
    decision of 13 December 2026 (sheet entry 2): the dashboard follows Umay."""
    history = round12_keyed_ghost(fresher)
    history.links, history.ghost_links = [*history.links, *history.ghost_links], []
    now = datetime.now(UTC).replace(microsecond=0)
    (dashboard,) = await dashboard_devices(sessions, monkeypatch, history, now)
    # Until 13 December the dashboard followed the link to Ghost: both sighted forms counted as
    # continued, the fresher one named the device (``old``: "Old Band", formerly "Band") and
    # Ghost's fingerprint was listed (three). Now it ignores that link, as Umay does.
    assert (dashboard["name"], dashboard["previous_names"]) == ("Band", ["Old Band"])
    plain = sorted(history.forms[i].fingerprint(0)[:12] for i in (0, 1))
    assert dashboard["fingerprints"] == plain
    signer, _ = _signers(history, random.Random(1))
    (row,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    assert (row["name"], row["previous_names"]) == ("Band", ["Old Band"])
    prints = sorted(keyed(signer, history.forms[i].fingerprint(0)) for i in (0, 1))
    assert (row["id"], row["fingerprints"]) == (prints[0], prints)


@pytest.mark.parametrize("case", sorted(FALLBACKS))
async def test_a_display_name_equal_to_its_fallback_is_not_told_apart(sessions, monkeypatch, case):
    """Round 12, finding 1 (kept with a key in round 12b): the row shows the name its sighting
    resolves to, so storing a display name equal to its fallback changes nothing: the same two
    keyed rows. Without key material the read refuses."""
    replies = await assert_invariant(sessions, monkeypatch, round12_fallback_name(case), seed=12)
    rows = replies[0]["devices"]
    name = FALLBACKS[case][1]
    if case == "withheld_fit_name":  # The FIT-shaped display name goes out as its label.
        assert sorted(row["name"] == name for row in rows) == [False, True]
    else:
        assert [row["name"] for row in rows] == [name, name]
    assert len({row["id"] for row in rows}) == 2


FIT_SHAPED = {
    "trailing_space": "garmin.fit." + "e" * 64 + " ",
    "case_change": "Garmin.Fit." + "E" * 64,
    "embedded": "my garmin.fit." + "e" * 64 + " watch",
}


@pytest.mark.parametrize("where", ["package", "display_name"])
@pytest.mark.parametrize("variant", sorted(FIT_SHAPED))
async def test_any_value_containing_a_fit_name_is_labelled_whole(
    sessions, monkeypatch, variant, where
):
    """Round 9, N2: the fail-closed rule matches a FIT device name anywhere in a host value and
    in any case; the whole value is labelled, never sent. Without key material the read
    refuses (round 12b)."""
    value = FIT_SHAPED[variant]
    if where == "package":
        shown = _google("Band", package=value)
    else:
        shown = _google(value, package="com.example.band")
    history = History([Form(shown, False, ("p", "p"))], [(0, "steps", 2, 0, 0)])
    now = datetime.now(UTC).replace(microsecond=0)
    signer, _ = _signers(history, random.Random(6))
    (row,) = (await umay_devices(sessions, monkeypatch, history, 0, signer, now))["devices"]
    field = "application" if where == "package" else "name"
    assert row[field] == signer.label("device", value)
    assert ("e" * 64) not in json.dumps(row).lower()
    assert await umay_devices(sessions, monkeypatch, history, 0, None, now) == NO_KEY


def _missing_key(monkeypatch) -> None:
    """Settings whose evidence key cannot be derived (production without a UI token): the real
    derivation fails, as on a misconfigured installation."""
    settings = Settings(
        _env_file=None, app_env="test", app_ui_token="synthetic-device-token-" + "0" * 24
    )
    missing = settings.model_copy(update={"app_ui_token": None, "app_env": "production"})
    monkeypatch.setattr(codex_health, "get_settings", lambda: missing)


REVIEWER_P12A9 = {
    # Round 12b: two histories that round 12's keyless read joined.
    # With a key, the answer is round 11's, as the reviewer recorded it.
    "distinct": [("Band", [], None), ("Band", ["Band Three"], None), ("Band Two", [], None)],
    "mixed": [
        ("Band Two", [], "WATCH"),
        ("com.example.band", [], None),
        ("com.example.band", ["Band Three"], None),
    ],
}


async def _reviewer_p12a9_history(sessions, case: str) -> list[str]:
    """Four same-time FITBIT steps sightings: A and T show one name (only T's package has an
    install suffix), B "Band Two" and C "Band Three" (in ``mixed``: no names for A and T, B a
    WATCH, C a PHONE). Through the owner's CLI: link(A,B), distinct(A,B), distinct(B,C) (not in
    ``mixed``), link(C,A), not-distinct(T,B); then A is re-sighted a day later."""
    mixed = case == "mixed"
    suffixes = ("", ".00000000-1111-4222-8333-000000000001")
    sources = [_google(None if mixed else "Band", package="com.example.band" + s) for s in suffixes]
    sources += [
        _google("Band Two", "WATCH" if mixed else None),
        _google("Band Three", "PHONE" if mixed else None),
    ]
    ids = [source_fingerprint(source) for source in sources]
    when = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
    async with sessions() as session:
        spans = {i: span(s, when, when, when) for i, s in zip(ids, sources, strict=True)}
        await repository.write_spans(session, "steps", spans, when)
        await session.commit()
    events = [("link", 0, 2), ("distinct", 0, 2)]
    events += [] if mixed else [("distinct", 2, 3)]
    events += [("link", 3, 0), ("not-distinct", 1, 2)]
    for decision, first, second in events:
        request = SourceDecision(decision, ids[first], ids[second])
        await decide_sources(sessions, "steps", request=request)
    later = when + timedelta(days=1)
    async with sessions() as session:
        await repository.write_spans(
            session, "steps", {ids[0]: span(sources[0], when, later, when)}, when
        )
        await session.commit()
    return ids


@pytest.mark.parametrize("case", sorted(REVIEWER_P12A9))
async def test_reviewer_p12a9_histories_refuse_without_the_key(sessions, monkeypatch, case):
    """Round 12b: through the ``health_archive`` tool, both histories refuse without the
    evidence key (value-free, nothing read) and give round 11's rows with it."""
    ids = await _reviewer_p12a9_history(sessions, case)
    call = {"tool": "health_archive", "arguments": {"action": "devices"}}
    _missing_key(monkeypatch)
    assert await run_health_tool(call, sessions) == (NO_KEY, False)
    monkeypatch.setattr(codex_health, "archive_evidence", _evidence(Bijection({})))
    result, success = await run_health_tool(call, sessions)
    assert success
    rows = sorted((r["name"], r["previous_names"], r["form_factor"]) for r in result["devices"])
    assert rows == REVIEWER_P12A9[case]
    assert not any(value[:12] in json.dumps(result) for value in ids)


async def test_without_the_key_umay_gets_no_device_list(sessions, monkeypatch, caplog):
    """Round 12b: when the evidence key cannot be derived, Umay's ``devices`` read refuses with
    the fixed ``archive_record_unavailable`` refusal before any sighting is read. The tool
    frame, the transfer receipt and the log carry no device name, count or id."""
    names = ["Synthetic Wrist Band", "Synthetic Ring", "Synthetic Scale"]
    sources = [_google(name, package=f"com.example.synthetic{i}") for i, name in enumerate(names)]
    when = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
    async with sessions() as session:
        spans = {source_fingerprint(s): span(s, when, when, when) for s in sources}
        await repository.write_spans(session, "steps", spans, when)
        await session.commit()
    prints = [source_fingerprint(source)[:12] for source in sources]
    _missing_key(monkeypatch)
    statements: list[str] = []
    engine = sessions.kw["bind"].sync_engine

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    caplog.set_level(logging.DEBUG)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        chat, socket, bridge = await started(sessions)
        reply, success = await tool(chat, bridge, {"action": "devices"})
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert (reply, success) == (NO_KEY, False)
    assert not any("raw_source_sightings" in statement for statement in statements)
    (call,) = receipts(socket)[-1]["calls"]
    sent = [json.dumps(socket.sent), json.dumps(bridge.sent), caplog.text, json.dumps(call)]
    for text in sent:
        for value in (*names, *prints, "com.example.synthetic"):
            assert value not in text
    # The receipt says only that the action was refused: no count, no row, no field of a row.
    assert (call["action"], call["outcome"]) == ("devices", "refused")
    assert set(call["counts"].values()) == {0} and call["unique_source_records"] is None
    assert call["fields"] == ["code", "error", "reason_codes[]", "schema_version"]


# Round 13: three FITBIT forms A, B, C that differ only in their display
# name, sighted in steps and heart-rate. The owner's decisions, in order: (data type, decision,
# first, second). ``same`` and ``cross`` leave A and C explicitly distinct yet joined through B;
# ``cycle`` links A -> B in steps and B -> A in heart-rate (then A is re-sighted a day later).
REVIEWER_P12A10 = {
    "same": [
        ("steps", "link", 0, 1),
        ("steps", "distinct", 0, 1),
        ("steps", "distinct", 0, 2),
        ("steps", "link", 1, 2),
        ("steps", "not-distinct", 0, 1),
    ],
    "cross": [("steps", "distinct", 0, 2), ("steps", "link", 0, 1), ("heart-rate", "link", 1, 2)],
    "cycle": [("steps", "link", 0, 1), ("heart-rate", "link", 1, 0)],
}
WHEN = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)


async def _three_forms(sessions, types=GOOGLE_TYPES) -> tuple[list[dict], list[str]]:
    sources = [_google(name) for name in ("A", "B", "C")]
    ids = [source_fingerprint(source) for source in sources]
    async with sessions() as session:
        for data_type in types:
            spans = {i: span(s, WHEN, WHEN, WHEN) for i, s in zip(ids, sources, strict=True)}
            await repository.write_spans(session, data_type, spans, WHEN)
        await session.commit()
    return sources, ids


async def _stored(sessions, data_type, decision, first, second) -> None:
    """Record a decision as an older version stored it, with no check: the history already in
    the archive (``decide_sources`` would refuse the last decision of each case now)."""
    async with sessions() as session:
        chains = await repository.load_chains(session, data_type)
        request = SourceDecision(decision, first, second)
        decision_id = await repository.record_decision(
            session, data_type, chains, now=WHEN, request=request
        )
        if decision == "link" and (first, second) not in chains.links:
            evidence = ChainEvidence(decided_by="owner", now=WHEN, decision_id=decision_id)
            await repository.insert_chain(
                session, data_type, chains, first, second, evidence_record=evidence
            )
        await session.commit()


async def _resight_first(sessions, sources, ids) -> None:
    later = WHEN + timedelta(days=1)
    async with sessions() as session:
        await repository.write_spans(
            session, "steps", {ids[0]: span(sources[0], WHEN, later, WHEN)}, later
        )
        await session.commit()


async def _chain_state(sessions) -> list:
    found = []
    async with sessions() as session:
        for data_type in GOOGLE_TYPES:
            chains = await repository.load_chains(session, data_type)
            found.append(
                (sorted(chains.links), dict(chains.chain_decisions), dict(chains.pair_decisions))
            )
    return found


@pytest.mark.parametrize("case", sorted(REVIEWER_P12A10))
async def test_decisions_that_join_distinct_devices_or_close_a_cycle_are_refused(sessions, case):
    """Round 13, A2: every decision but the last is accepted; the last would put two forms the
    owner decided are distinct into one device (``same``: by reviving A -> B; ``cross``: through
    B -> C in another data type) or close a cycle of live links across data types (``cycle``),
    so it is refused and nothing is written."""
    _, ids = await _three_forms(sessions)
    *accepted, last = REVIEWER_P12A10[case]
    for data_type, decision, first, second in accepted:
        request = SourceDecision(decision, ids[first], ids[second])
        await decide_sources(sessions, data_type, request=request)
    before = await _chain_state(sessions)
    data_type, decision, first, second = last
    with pytest.raises(DecisionRefused):
        await decide_sources(
            sessions, data_type, request=SourceDecision(decision, ids[first], ids[second])
        )
    assert await _chain_state(sessions) == before


# What the dashboard shows for each such history already stored (unchanged in round 13).
DASHBOARD_P12A10 = {
    "same": [("C", ["A", "B"])],
    "cross": [("C", ["A", "B"])],
    "cycle": [("A", ["B"]), ("C", [])],
}


@pytest.mark.parametrize("case", sorted(REVIEWER_P12A10))
async def test_umay_refuses_devices_the_owner_said_are_distinct_or_that_cycle(
    sessions, monkeypatch, case
):
    """Round 13, A1: for a history already stored with such a component, Umay's keyed devices
    read refuses with one fixed, value-free code instead of naming a device that joins two forms
    the owner decided are distinct, or that a cycle of live links renames back and forth. The
    dashboard is unchanged (its rows are pinned as they are)."""
    sources, ids = await _three_forms(sessions)
    for data_type, decision, first, second in REVIEWER_P12A10[case]:
        await _stored(sessions, data_type, decision, ids[first], ids[second])
    if case == "cycle":
        await _resight_first(sessions, sources, ids)
    async with sessions() as session:
        rows = (await devices_view.device_report(session))["devices"]
    assert sorted((row["name"], row["previous_names"]) for row in rows) == DASHBOARD_P12A10[case]
    call = {"tool": "health_archive", "arguments": {"action": "devices"}}
    monkeypatch.setattr(codex_health, "archive_evidence", _evidence(Bijection({})))
    result, success = await run_health_tool(call, sessions)
    assert (result, success) == (INCONSISTENT, False)
    _missing_key(monkeypatch)
    monkeypatch.setattr(codex_health, "archive_evidence", archive_evidence)
    assert await run_health_tool(call, sessions) == (NO_KEY, False)


async def test_a_consistent_chain_of_three_forms_is_still_one_device(sessions, monkeypatch):
    """Round 13, A1 control: A -> B -> C with no distinct pair and no cycle is one device C."""
    _, ids = await _three_forms(sessions)
    for first, second in ((0, 1), (1, 2)):
        await decide_sources(
            sessions, "steps", request=SourceDecision("link", ids[first], ids[second])
        )
    monkeypatch.setattr(codex_health, "archive_evidence", _evidence(Bijection({})))
    call = {"tool": "health_archive", "arguments": {"action": "devices"}}
    result, success = await run_health_tool(call, sessions)
    assert success
    assert [(row["name"], row["previous_names"]) for row in result["devices"]] == [
        ("C", ["A", "B"])
    ]


# Round 14: a cycle stored by an older version, A -> B -> C in steps and
# C -> B -> A in heart-rate (every link accepted on dev).
STORED_CYCLE = [("steps", 0, 1), ("steps", 1, 2), ("heart-rate", 2, 1), ("heart-rate", 1, 0)]


async def _stored_cycle(sessions) -> list[str]:
    _, ids = await _three_forms(sessions)
    for data_type, first, second in STORED_CYCLE:
        await _stored(sessions, data_type, "link", ids[first], ids[second])
    return ids


@pytest.mark.parametrize("link", range(len(STORED_CYCLE)))
async def test_any_reject_of_a_stored_cycle_is_accepted(sessions, link):
    """Round 14: a reject only removes a live link, so it is never refused, whatever the chains
    hold: the owner can always start repairing a cycle an older version stored."""
    ids = await _stored_cycle(sessions)
    data_type, first, second = STORED_CYCLE[link]
    await decide_sources(
        sessions, data_type, request=SourceDecision("reject", ids[first], ids[second])
    )
    async with sessions() as session:
        assert not (await repository.load_chains(session, data_type)).live(ids[first], ids[second])


@pytest.mark.parametrize("link", range(len(STORED_CYCLE)))
async def test_a_distinct_that_leaves_the_two_forms_joined_is_refused(sessions, link):
    """Round 14: ``distinct`` on one link of the stored cycle leaves the two forms one device
    through the other data type's links, so it would add a pair the owner decided distinct to
    one device: refused, naming what to reject (a reject is always accepted)."""
    ids = await _stored_cycle(sessions)
    data_type, first, second = STORED_CYCLE[link]
    with pytest.raises(DecisionRefused, match="distinct was not saved"):
        await decide_sources(
            sessions, data_type, request=SourceDecision("distinct", ids[first], ids[second])
        )


async def test_rejects_repair_a_stored_cycle_and_bring_back_the_umay_list(sessions, monkeypatch):
    """Round 14: the reviewer's history. Umay refuses while the cycle is live; rejecting the two
    heart-rate links one after the other is accepted, and the list comes back: one device C,
    formerly A and B (the steps chain)."""
    ids = await _stored_cycle(sessions)
    monkeypatch.setattr(codex_health, "archive_evidence", _evidence(Bijection({})))
    call = {"tool": "health_archive", "arguments": {"action": "devices"}}
    assert await run_health_tool(call, sessions) == (INCONSISTENT, False)
    for first, second in ((2, 1), (1, 0)):
        request = SourceDecision("reject", ids[first], ids[second])
        await decide_sources(sessions, "heart-rate", request=request)
    result, success = await run_health_tool(call, sessions)
    assert success
    assert [(row["name"], row["previous_names"]) for row in result["devices"]] == [
        ("C", ["A", "B"])
    ]


async def test_a_link_that_closes_a_cycle_inside_a_stored_one_is_refused(sessions):
    """Round 14: steps A -> B -> C and heart-rate C -> A (stored by an older version); a weight
    link A -> C is a new live edge whose end already reaches its start, so it closes a new cycle
    and is refused, though every form is already in one cycle."""
    _, ids = await _three_forms(sessions, ("steps", "heart-rate", "weight"))
    for data_type, first, second in (("steps", 0, 1), ("steps", 1, 2), ("heart-rate", 2, 0)):
        await _stored(sessions, data_type, "link", ids[first], ids[second])
    with pytest.raises(DecisionRefused, match="close a cycle"):
        await decide_sources(sessions, "weight", request=SourceDecision("link", ids[0], ids[2]))
    async with sessions() as session:
        assert not (await repository.load_chains(session, "weight")).links


ALL_DECISIONS = ("link", "confirm", "reject", "distinct", "not-distinct")
DECISION_TYPES = ("steps", "heart-rate", "weight")


def _measure(state: dict) -> tuple[frozenset, frozenset]:
    """Written here, apart from the code under test: the live edges (all data types together)
    that lie on a directed cycle, and the owner-distinct pairs whose two forms live links join
    into one device. Liveness is each data type's own (``Chains.live``: links, decisions,
    refutations and premises)."""
    edges = {
        (old, new)
        for chains in state.values()
        for old, new in chains.links
        if old != new and chains.live(old, new)
    }
    after: dict[str, set[str]] = {}
    for old, new in edges:
        after.setdefault(old, set()).add(new)

    def reaches(start: str, goal: str) -> bool:
        seen, frontier = set(), [start]
        while frontier:
            current = frontier.pop()
            if current == goal:
                return True
            if current not in seen:
                seen.add(current)
                frontier.extend(after.get(current, ()))
        return False

    cycle_edges = frozenset(edge for edge in edges if reaches(edge[1], edge[0]))
    group: dict[str, str] = {}

    def root(name: str) -> str:
        while group.setdefault(name, name) != name:
            name = group[name]
        return name

    for old, new in edges:
        group[root(old)] = root(new)
    pairs = {
        pair
        for chains in state.values()
        for pair, made in chains.pair_decisions.items()
        if made == "distinct"
    }
    return cycle_edges, frozenset(pair for pair in pairs if root(pair[0]) == root(pair[1]))


def _apply(chains: Chains, decision: str, first: str, second: str) -> None:
    recorded = (first, second) in chains.links
    chains.decide(decision, first, second)
    if decision == "link" and not recorded:
        chains.add(first, second)


@pytest.mark.parametrize("seed", range(60))
def test_no_accepted_decision_makes_chains_worse_and_rejects_always_repair(seed):
    """Round 14, the invariant, over random decision sequences from an arbitrary stored state
    (an older version checked nothing; round 15: with premised links and refutations too): the
    SETS of cycle edges and of joined distinct pairs after an accepted decision are subsets of
    those before it; a reject of a live link is never refused; a distinct after which its two
    forms are no longer one device is never refused; and rejecting the live links one by one
    always reaches chains with neither."""
    rng = random.Random(seed)
    sources = [_google(name) for name in "ABCD"]
    ids = [source_fingerprint(source) for source in sources]
    state = {data_type: Chains() for data_type in DECISION_TYPES}
    for chains in state.values():
        for fingerprint, source in zip(ids, sources, strict=True):
            chains.set_span(fingerprint, span(source, WHEN, WHEN, WHEN))
        for _ in range(rng.randrange(0, 5)):
            chains.add(*rng.sample(ids, 2))
        for _ in range(rng.randrange(0, 3)):
            chains.decide(rng.choice(ALL_DECISIONS), *rng.sample(ids, 2))
        # Round 15: links decided on another link (premises) and refuted links.
        for _ in range(rng.randrange(0, 3)):
            premise = frozenset({tuple(rng.sample(ids, 2))})
            chains.add(*rng.sample(ids, 2), premise=premise)
        if chains.links and rng.random() < 0.5:
            chains.refute([rng.choice(sorted(chains.links))])
    for _ in range(30):
        data_type, decision = rng.choice(DECISION_TYPES), rng.choice(ALL_DECISIONS)
        first, second = rng.sample(ids, 2)
        others = {other: state[other] for other in DECISION_TYPES if other != data_type}
        before = _measure(state)
        planned = {**state, data_type: state[data_type].copy()}
        _apply(planned[data_type], decision, first, second)
        try:
            check(state[data_type], decision, first, second, others, data_type)
        except DecisionRefused:
            assert decision != "reject" or not state[data_type].live(first, second), seed
            # A distinct that leaves the two forms in two devices only separates: never refused.
            assert decision != "distinct" or _measure_joined(planned, first, second), seed
            continue
        after = _measure(planned)
        assert after[0] <= before[0] and after[1] <= before[1], (seed, decision, before, after)
        state = planned
    for data_type, chains in state.items():
        others = {other: state[other] for other in DECISION_TYPES if other != data_type}
        for old, new in sorted(chains.links):
            if old != new and chains.live(old, new):
                check(chains, "reject", old, new, others, data_type)
                _apply(chains, "reject", old, new)
    assert _measure(state) == (frozenset(), frozenset()), seed


def _measure_joined(state: dict, first: str, second: str) -> bool:
    """Whether live links of all data types join the two forms into one device."""
    edges = [
        (old, new)
        for chains in state.values()
        for old, new in chains.links
        if old != new and chains.live(old, new)
    ]
    joined, frontier = {first}, [first]
    while frontier:
        current = frontier.pop()
        for old, new in edges:
            for one, other in ((old, new), (new, old)):
                if one == current and other not in joined:
                    joined.add(other)
                    frontier.append(other)
    return second in joined


async def test_a_refused_distinct_says_it_was_not_saved_and_names_the_joining_path(sessions):
    """Round 15: heart-rate A -> B and weight B -> C, then steps distinct
    A C. The forms stay one device through the other data types, so the distinct is refused;
    the message (local to the owner, never sent to Umay) says it was not saved, shows one path
    that still joins them with directions, data types and unique prefixes, and what to do."""
    _, ids = await _three_forms(sessions, ("steps", "heart-rate", "weight"))
    for data_type, first, second in (("heart-rate", 0, 1), ("weight", 1, 2)):
        request = SourceDecision("link", ids[first], ids[second])
        await decide_sources(sessions, data_type, request=request)
    before = await _chain_state(sessions)
    a, b, c = (fingerprint[:12] for fingerprint in ids)
    with pytest.raises(DecisionRefused) as refused:
        await decide_sources(sessions, "steps", request=SourceDecision("distinct", ids[0], ids[2]))
    assert str(refused.value) == (
        f"distinct was not saved: {a} and {c} would still be one device, joined by live chains: "
        f"{a} -> {b} (heart-rate), {b} -> {c} (weight). That is one path; others may also join "
        "them. If they are two devices, reject the wrong chain in its data type (healthos "
        "identity-decide reject --data-type <type> --from <from> --to <to>), then decide "
        "distinct again."
    )
    assert await _chain_state(sessions) == before
    # The advice works: reject the heart-rate link, and the distinct is accepted.
    await decide_sources(sessions, "heart-rate", request=SourceDecision("reject", ids[0], ids[1]))
    await decide_sources(sessions, "steps", request=SourceDecision("distinct", ids[0], ids[2]))
