"""Short, stable error summaries for status endpoints and checkpoint rows.

`str(exc)` can carry upstream response text into the UI and the database. Status rows
keep only the exception class name plus a short code when one is known, for example
``GoogleHealthError (http_403)``. Rejected response contents stay in the raw archive.

Response validation failures (``InvalidResponseError``) take precedence over
HTTP status fields: they classify as ``invalid_response``, are never transient
and keep the saved pagination token, whatever code or text the body carried.
"""

from __future__ import annotations

import httpx

from app.db.conflicts import (
    CONFLICT_ATTEMPTS,
    database_conflict,
    primary_key_collision,
    retry_database_conflicts,
)
from app.google_health.errors import GoogleHealthError, GoogleHealthErrorCode
from app.google_health.oauth import OAuthError
from app.google_health.pagination import RepeatedPageTokenError

__all__ = [
    "CONFLICT_ATTEMPTS",
    "database_conflict",
    "error_code",
    "error_summary",
    "is_transient",
    "primary_key_collision",
    "retry_database_conflicts",
]


def error_summary(exc: BaseException) -> str:
    code = error_code(exc)
    name = type(exc).__name__
    return f"{name} ({code})" if code else name


def error_code(exc: BaseException) -> str | None:
    if conflict := database_conflict(exc):
        return conflict
    if isinstance(exc, RepeatedPageTokenError):
        return "repeated_page_token"
    if isinstance(exc, (GoogleHealthError, OAuthError)):
        if exc.code is not None:
            return exc.code.value
        if exc.http_status is not None:
            return f"http_{exc.http_status}"
    return None


def is_transient(exc: BaseException) -> bool:
    """Retry only known network, rate-limit, server and database-conflict failures."""
    if isinstance(exc, OAuthError):
        return exc.transient
    if isinstance(exc, httpx.TransportError) or database_conflict(exc):
        return True
    if isinstance(exc, GoogleHealthError):
        if exc.code is not None:
            return exc.code == GoogleHealthErrorCode.CONNECTION
        return exc.http_status == 429 or (
            exc.http_status is not None and 500 <= exc.http_status < 600
        )
    return False
