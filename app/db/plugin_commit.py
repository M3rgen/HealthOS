"""Classify database failures that can obscure an in-flight commit."""

from asyncpg import InterfaceError as AsyncpgInterfaceError
from asyncpg import InternalClientError, PostgresError
from sqlalchemy.exc import DBAPIError

_DRIVER_INTERRUPTS = (AsyncpgInterfaceError, InternalClientError, OSError)
COMMIT_ERRORS = (DBAPIError, PostgresError, *_DRIVER_INTERRUPTS)


def commit_ack_lost(error: BaseException) -> bool:
    original = error.orig if isinstance(error, DBAPIError) else error
    state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if isinstance(state, str):
        return state.startswith("08") or state in {"40003", "57P01", "57P02"}
    cause = getattr(original, "__cause__", None)
    return isinstance(original, _DRIVER_INTERRUPTS) or (
        isinstance(error, DBAPIError)
        and (error.connection_invalidated or isinstance(cause, _DRIVER_INTERRUPTS))
    )
