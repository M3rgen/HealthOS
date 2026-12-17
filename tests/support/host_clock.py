"""The host's own clock, for what a program outside Python compares with the real time.

``make test-clock`` shifts the clock inside CPython only. OpenSSL still checks a certificate's
validity, and a child process still compares file times, against the host's clock.
"""

from __future__ import annotations

from datetime import UTC, datetime

from time_machine import escape_hatch


def host_now() -> datetime:
    # The escape hatch reads what the first shift saved; before any shift it crashes the process.
    if escape_hatch.is_travelling():
        return escape_hatch.datetime.datetime.now(UTC)
    return datetime.now(UTC)


def both_clocks() -> tuple[datetime, datetime]:
    """The earlier and the later of the suite's clock and the host's, which are one unless shifted.

    A certificate that the application and OpenSSL both judge is valid around both, or over
    before both.
    """
    earlier, later = sorted((datetime.now(UTC), host_now()))
    return earlier, later
