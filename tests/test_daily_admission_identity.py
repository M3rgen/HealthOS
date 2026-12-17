"""Retained metadata identity, safe publication and the exact sleep handoff."""

import sys
from hashlib import sha256

import pytest
from support.daily_admission import (
    check_bare_and_quoted_identity_do_not_merge,
    check_sleep_source_token_cannot_equal_text_object_or_null,
    check_sleep_timeline_operand,
    check_typed_metadata_never_leaks_into_public_json,
)

from app.core.daily_operands import OperandIssue, exact_json_loads, wire_operand
from app.core.retained_identity import identity_chunks, identity_size


@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("digits", [640, 641, 4096, 4097, 4300, 4301, 5000, 20001])
def test_integer_token_type_and_ceiling(monkeypatch, sign, digits):
    before = sys.get_int_max_str_digits()
    with monkeypatch.context() as context:
        context.setattr(sys, "get_int_max_str_digits", lambda: 640)
        spelling = sign + "9" * digits
        value = exact_json_loads(spelling, retain_wire_types=True)
        if digits <= 640:
            assert isinstance(value, int)
        else:
            assert value and not isinstance(value, (str, dict, int))
        signed = spelling.encode()
        assert identity_size({"n": value}) == len(signed) + len(b'{"n":}')
        expected = (
            signed
            if len(signed) <= 20_000
            else b"\x00I" + len(signed).to_bytes(8, "big") + sha256(signed).digest()
        )
        assert b"".join(identity_chunks(value)) == expected
        if digits > 4096:
            assert wire_operand(value) is OperandIssue.TOO_LONG
    assert sys.get_int_max_str_digits() == before
    with monkeypatch.context() as context:
        context.setattr(sys, "get_int_max_str_digits", lambda: 0)
        assert isinstance(exact_json_loads(spelling, retain_wire_types=True), int) == (
            digits <= 4300
        )


async def test_sleep_source_token_cannot_equal_text_object_or_null(sessions):
    await check_sleep_source_token_cannot_equal_text_object_or_null(sessions)


@pytest.mark.parametrize(
    "location",
    ["extra", "measurementMethod", "recordingMethod", "device", "dailyRestingHeartRateMetadata"],
)
async def test_bare_and_quoted_identity_do_not_merge(sessions, location):
    await check_bare_and_quoted_identity_do_not_merge(sessions, location)


async def test_typed_metadata_never_leaks_into_public_json(sessions):
    await check_typed_metadata_never_leaks_into_public_json(sessions)


async def test_bare_long_period_stays_null_on_canonical_timeline(sessions):
    await check_sleep_timeline_operand(
        sessions, "duration", "1." + "1" * 4096, "unsupported_or_missing_value:period_seconds"
    )


async def test_bare_underflow_minutes_stay_absent_on_timeline(sessions):
    await check_sleep_timeline_operand(
        sessions, "minutesAsleep", "1e-325", "unsupported_or_missing_value:asleep_seconds"
    )
