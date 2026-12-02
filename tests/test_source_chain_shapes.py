"""Source chains that are not chains: joins and cycles, and the pair questions on them."""

from app.services.identities.source_chain_model import Chains
from app.services.identities.source_chain_state import ChainHistory

A, B, C, Z = (letter * 16 for letter in "abcz")


def chains(*links, **history):
    return Chains(
        links=links,
        decided_by=dict.fromkeys(links, "reconciler"),
        history=ChainHistory(**history),
    )


def test_two_sources_continuing_as_one_is_a_problem():
    assert chains((A, C), (B, C)).problems() == [f"{C[:12]} continues 2 live sources"]


def test_live_links_in_a_circle_are_a_cycle_from_every_start():
    looped = chains((A, B), (B, A))
    assert looped.problems() == [
        f"live links from {A[:12]} close a cycle",
        f"live links from {B[:12]} close a cycle",
    ]
    assert looped.reaches(A, B)
    # A target never met within the longest chain: the circle counts as reaching it.
    assert looped.reaches(A, Z)
    assert not chains((A, B)).reaches(B, A)


def test_a_source_is_never_distinct_from_itself_and_unknown_spans_are_compatible():
    plain = chains((A, B))
    assert not plain.distinct(A, A)
    assert not plain.certainly_distinct(A, A)
    assert plain.compatible(A, B)


def test_the_owners_pair_decisions_decide_and_keep_evidence_out():
    apart = chains((A, B), pair_decisions={(A, B): "distinct"})
    assert apart.owner_decided_distinct(A, B)
    # A decided pair is never "certainly distinct" by evidence: the owner's word stands.
    assert not apart.certainly_distinct(A, B)
    together = chains((A, B), pair_decisions={(A, B): "not-distinct"})
    assert not together.owner_decided_distinct(A, B)
