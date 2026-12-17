"""Controls for method-scoped evidence."""

import pytest
from support.daily_admission import (
    NO_FALLBACK_CONSUMERS,
    check_admission_is_storage_and_proof_neutral,
    check_missing_method_keeps_only_its_own_evidence,
    check_no_wire_fallback_downstream,
    check_no_wire_fallback_for_any_basis,
    check_replay_replaces_attachment_and_bridge,
)
from support.daily_neutrality import CASES as NEUTRALITY_CASES


@pytest.mark.parametrize(
    "offset, breaks", [(-15, False), (-14, True), (-1, True), (0, False), (1, False)]
)
async def test_missing_method_keeps_only_its_own_evidence(sessions, offset, breaks):
    await check_missing_method_keeps_only_its_own_evidence(sessions, offset, breaks)


async def test_replay_replaces_attachment_and_bridge(sessions, monkeypatch):
    await check_replay_replaces_attachment_and_bridge(sessions, monkeypatch)


async def test_no_wire_fallback_for_any_basis(sessions, monkeypatch):
    await check_no_wire_fallback_for_any_basis(sessions, monkeypatch)


@pytest.mark.parametrize("case", list(NEUTRALITY_CASES))
async def test_admission_is_storage_and_proof_neutral(sessions, case):
    await check_admission_is_storage_and_proof_neutral(sessions, case)


@pytest.mark.parametrize("consumer", NO_FALLBACK_CONSUMERS)
async def test_no_wire_fallback_downstream(sessions, monkeypatch, consumer):
    await check_no_wire_fallback_downstream(sessions, monkeypatch, consumer)
