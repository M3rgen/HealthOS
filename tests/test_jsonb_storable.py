"""One jsonb check for the webhook ingest and the record write path, #229's guard included."""

import json
import math

import pytest

from app.google_health import jsonb
from app.services.synchronization import webhook_metadata
from app.sync import webhook_processing


def test_webhook_modules_share_the_one_check_and_sentinel():
    for module in (webhook_metadata, webhook_processing):
        assert module.UNPARSED_BODY is jsonb.UNPARSED_BODY
        assert module.jsonb_storable is jsonb.jsonb_storable
    assert webhook_metadata.storable_text is jsonb.storable_text


def test_an_unparsed_body_is_never_storable():
    # #229: the sentinel is a plain object(); without the guard the walk would accept it.
    assert jsonb.jsonb_storable(jsonb.UNPARSED_BODY) is False
    assert webhook_metadata.parse_webhook_body(b'{"a": 1, "a": 2}') is jsonb.UNPARSED_BODY
    assert webhook_metadata.parse_webhook_body(b"\xff") is jsonb.UNPARSED_BODY


@pytest.mark.parametrize(
    "value",
    [
        "a\x00b",
        "\ud800",
        {"\udfff": 1},
        {"key\x00": 1},
        float("nan"),
        [1, [float("inf")]],
        json.loads('{"x": 1e400}'),
    ],
)
def test_values_postgresql_refuses(value):
    assert jsonb.jsonb_storable(value) is False


@pytest.mark.parametrize("value", [None, 0, 1.5, "ç\U0001f600", {"a": [True, None]}, []])
def test_ordinary_values_pass(value):
    assert jsonb.jsonb_storable(value) is True


def test_deep_nesting_has_no_recursion_limit_of_its_own():
    value: object = "x\x00"
    for _ in range(50_000):
        value = [value]
    assert jsonb.jsonb_storable(value) is False


def test_respelling_tries_only_what_jsonb_respells_and_restores_the_body():
    from app.core.normalization import canonical_json
    from scripts.verify_package import RESPELLING_POSITIONS, reproduced_by_respelling

    written = {"a": -0.0, "b": [1.5e16, 0.0], "c": 10**17, "d": {"e": 2.5}}
    read_back = json.loads(
        json.dumps({"a": 0.0, "b": [15 * 10**15, 0.0], "c": 10**17, "d": {"e": 2.5}})
    )
    before = canonical_json(read_back)
    target = canonical_json(written)
    assert reproduced_by_respelling(read_back, lambda body: canonical_json(body) == target)
    assert canonical_json(read_back) == before
    # 1.5 is never respelled as 0.0, and 2e16 never as 10**16.
    for edited, original in (({"v": 0.0}, {"v": 1.5}), ({"v": 10**16}, {"v": 2e16})):
        expected = canonical_json(original)
        assert (
            reproduced_by_respelling(edited, lambda b, e=expected: canonical_json(b) == e) is False
        )
    assert reproduced_by_respelling(0.0, lambda body: canonical_json(body) == "-0.0")
    # Past the bound the answer is unresolved, never a guess.
    crowded = [0.0] * (RESPELLING_POSITIONS + 1)
    assert reproduced_by_respelling(crowded, lambda body: False) is None
    assert canonical_json(crowded) == canonical_json([0.0] * (RESPELLING_POSITIONS + 1))


def test_stored_json_is_judged_from_its_text():
    from app.core.jsonb import stored_json
    from app.core.normalization import canonical_json

    # A writer's text and jsonb's exact-decimal spelling of the same doubles both read back.
    # Canonical bytes, not equality: Python equality cannot tell -0.0 from 0.0 or 1.0 from 1.
    written = {"v": 1.5, "small": 1e-07, "tenth": 0.1, "big": 1e16, "n": -0.0, "i": 12, "one": 1.0}
    assert canonical_json(stored_json(json.dumps(written))) == canonical_json(written)
    as_jsonb = (
        '{"i": 12, "n": 0.0, "v": 1.5, "big": 10000000000000000, "small": 0.0000001, '
        '"tenth": 0.1, "one": 1.0}'
    )
    assert canonical_json(stored_json(as_jsonb)) == canonical_json(dict(written, n=0.0, big=10**16))
    assert type(stored_json("1.0")) is float and type(stored_json("1")) is int
    assert math.copysign(1.0, stored_json("-0.0")) == -1.0
    # The document null reads as None; absent text (SQL NULL) is not a document.
    assert stored_json("null") is None
    with pytest.raises(ValueError, match="absent"):
        stored_json(None)
    for text in (
        '{"v":1.50000000000000001}',  # decodes to the same double as 1.5, but is not it
        '{"v":0.1000000000000000055511151231257827}',
        '{"v":2,"v":1.5}',
        '{"a":{"b":1,"b":1}}',
        '{"v":1e-9999999999999999999}',  # past the decimal exponent range
        '{"v":NaN}',
        '{"v":Infinity}',
        "[1e400]",
    ):
        with pytest.raises(ValueError):
            stored_json(text)
