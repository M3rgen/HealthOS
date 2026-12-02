"""The owner's source tools: the source listing, fingerprint prefixes and refusal reasons."""

from datetime import timedelta

import pytest
from identity_records import HEART, OLD_NAME, T0, fitbit, heart, store

from app.parsers.identity import source_fingerprint
from app.services.identities.identity_backfill import identity_backfill
from app.services.identities.identity_decisions import (
    DecisionRefused,
    _chain_problem,
    check,
    decide_sources,
    list_sources,
    match,
)
from app.services.identities.identity_options import SourceDecision
from app.services.identities.source_chain_model import Chains

CHARGE = "Example Charge"
BAND = source_fingerprint(fitbit(OLD_NAME))
OTHER = source_fingerprint(fitbit(CHARGE))
A, B, C, D = (letter * 16 for letter in "abcd")


def test_a_prefix_names_exactly_one_source():
    chains = Chains(spans={"abcdef0123": None, "abcdef4567": None, "fedcba0000": None})
    assert match(chains, " FEDCBA ") == "fedcba0000"
    with pytest.raises(DecisionRefused, match="at least 6 characters"):
        match(chains, "abc")
    with pytest.raises(DecisionRefused, match="no source of this data type has a fingerprint"):
        match(chains, "012345")
    with pytest.raises(DecisionRefused, match="names 2 sources; give more characters"):
        match(chains, "abcdef")
    with pytest.raises(DecisionRefused, match="no source of heart-rate has been seen"):
        match(Chains(), "abcdef", "heart-rate")


def test_a_decision_must_be_known_and_name_two_sources():
    chains = Chains(spans={A: None, B: None})
    with pytest.raises(DecisionRefused, match="unknown decision 'merge'"):
        check(chains, "merge", A, B)
    with pytest.raises(DecisionRefused, match="the two fingerprints are the same"):
        check(chains, "link", A, A)


def test_a_refused_link_names_the_chain_to_reject_first():
    chains = Chains(links=[(A, B), (B, C)], decided_by={(A, B): "reconciler", (B, C): "reconciler"})
    forked = _chain_problem(chains, A, D, ["fork"])
    assert forked.startswith(f"{A[:12]} already continues as {B[:12]} (a live chain")
    joined = _chain_problem(chains, D, B, ["join"])
    assert joined == f"{B[:12]} already continues {A[:12]} (a live chain): reject that chain first"
    cycle = _chain_problem(chains, C, A, ["cycle"])
    assert f"({A[:12]} -> {B[:12]} -> {C[:12]})" in cycle
    assert f"reject the chain {B[:12]} -> {C[:12]}" in cycle
    assert _chain_problem(chains, D, A, ["one", "two"]) == "one; two"


async def two_bands(sessions):
    for minute in range(3):
        at = T0 + timedelta(minutes=minute)
        await store(
            sessions, HEART, heart(60 + minute, at=at), heart(60 + minute, at=at, name=CHARGE)
        )
    await identity_backfill(sessions)


async def test_the_listing_shows_each_source_its_device_and_decisions(sessions):
    await two_bands(sessions)
    listed = await list_sources(sessions, "heart-rate")
    assert listed["data_type"] == "heart-rate"
    sources = {item["fingerprint"]: item for item in listed["sources"]}
    assert set(sources) == {BAND[:12], OTHER[:12]}
    band = sources[BAND[:12]]
    assert band["device"] == [] and band["distinct_from"] == []
    assert band["first_seen"] <= band["last_seen"]
    await decide_sources(
        sessions, "heart-rate", request=SourceDecision("link", BAND[:12], OTHER[:12])
    )
    linked = {
        item["fingerprint"]: item
        for item in (await list_sources(sessions, "heart-rate"))["sources"]
    }
    assert linked[BAND[:12]]["device"] == [OTHER[:12]]
    assert linked[OTHER[:12]]["device"] == [BAND[:12]]
    for decision in ("reject", "distinct"):
        await decide_sources(
            sessions, "heart-rate", request=SourceDecision(decision, BAND[:12], OTHER[:12])
        )
    apart = {
        item["fingerprint"]: item
        for item in (await list_sources(sessions, "heart-rate"))["sources"]
    }
    assert apart[BAND[:12]]["device"] == [] and apart[BAND[:12]]["distinct_from"] == [OTHER[:12]]


async def test_an_empty_data_type_lists_no_sources(sessions):
    listed = await list_sources(sessions, "steps")
    assert listed["sources"] == [] and listed["chains"] == []
