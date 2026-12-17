"""Whether PostgreSQL text/jsonb can hold an unmodified parsed source value.

Shared by the webhook ingest and the record write path (app/services/raw_rejections.py),
so both refuse exactly the same values and neither sanitizes one to make it fit.
"""

import math
import re
from typing import Any

# One strict reading and one set of writer alternatives for every retained-digest check.
from scripts.verify_package import canonical_digest, retained_json

# PostgreSQL text and jsonb hold neither U+0000 nor an unpaired surrogate.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")
# Distinct from JSON null: no parsed value or element boundaries are available.
UNPARSED_BODY = object()


def storable_text(value: str) -> bool:
    return _UNSTORABLE_TEXT.search(value) is None


def jsonb_storable(value: object) -> bool:
    """Whether jsonb can hold a parsed value; json.loads also accepts NaN and 1e400.

    An unparsed body (UNPARSED_BODY) has no value at all and is never storable.
    Iterative so it sets no depth limit of its own: json.loads and canonical_json (C, one
    recursion level per nesting) already accept depths where a recursive Python walk, at
    two frames per level, raises RecursionError and would fail the ingest.
    """
    if value is UNPARSED_BODY:
        return False
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if not storable_text(item):
                return False
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, dict):
            if not all(storable_text(key) for key in item):
                return False
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def has_potentially_respelled_number(body: object) -> bool:
    """Whether a value read back from jsonb may hold a number jsonb respelled.

    jsonb keeps numbers as values: ``-0.0`` reads back as ``0.0`` and a float written with an
    exponent (``1e+16``) as an integer, so such a body cannot reproduce the digest of the text
    its writer hashed. A zero or a 17-digit integer is where that can have happened.
    """
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, float) and value == 0.0:
            return True
        elif isinstance(value, int) and abs(value) >= 10**16:
            return True
    return False


def stored_json(text: str | bytes | None) -> Any:
    """The value of retained stored JSON text, read the one strict way (ValueError if not).

    The rules live in scripts/verify_package.py (retained_json), so the standalone package
    verifier and every check here refuse exactly the same text: a number that only rounds to
    the writer's double (``1.50000000000000001`` decodes like ``1.5`` but is not it), a member
    name repeated after unescaping, U+0000 or an unpaired surrogate in a key or string, NaN,
    Infinity or invalid JSON. Absent text (SQL NULL) is no document at all, not ``null``.
    """
    return retained_json(_decoded(text))


def _decoded(text: str | bytes | None) -> str | None:
    # Stored bytes (the test engine's retained_text) must be UTF-8: else ValueError.
    return text.decode("utf-8") if isinstance(text, bytes) else text


# No writer produced this stored text (stored_json refused it): a digest check is a mismatch.
NOT_A_WRITER_BODY = object()
# The text nests deeper than this reader's recursion limit: neither verified nor refused.
READER_LIMIT = object()


def stored_body(text: str | bytes | None) -> object:
    """stored_json for a digest check, or NOT_A_WRITER_BODY / READER_LIMIT instead of raising.

    A verifier hashes this value, never a body its driver decoded: a float decoder rounds a
    stored decimal to the nearest double, so a body changed past double precision would hash
    as the writer's. The refused text is not kept, so no caller can echo it.
    """
    try:
        return stored_json(text)
    except RecursionError:
        return READER_LIMIT
    except ValueError:
        return NOT_A_WRITER_BODY


def readable(body: object) -> bool:
    """Whether stored_body read a value (neither refused nor past the reader's limit)."""
    return body is not NOT_A_WRITER_BODY and body is not READER_LIMIT


# Verdicts of a retained digest check on text stored_body did not read (FamilyChecks counts).
MISMATCH = "mismatch"
HISTORICAL = "historical-text"
READER = "reader-limit"


def refused_text(stored: str | bytes | None, body: object, expected: str) -> str:
    """READER past the reader's limit, HISTORICAL for a pre-jsonb writer's text, else MISMATCH."""
    if body is READER_LIMIT:
        return READER
    return HISTORICAL if historical_text(stored, expected) else MISMATCH


def historical_text(text: str | bytes | None, expected: str) -> bool:
    """Whether text stored_body refused is a body a test-engine writer from before jsonb produced.

    Such a writer stored U+0000 in a string, which every writer refuses since (jsonb cannot hold
    it). The text is historical, not corrupt, when it is otherwise the strict reading's and its
    value has the retained digest. It is still never verified.
    """
    try:
        return canonical_digest(retained_json(_decoded(text), historical=True)) == expected
    except (ValueError, RecursionError):
        return False
