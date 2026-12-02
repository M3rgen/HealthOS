"""Request-scoped gaps in a plugin-backed read model."""

from typing import Literal, TypedDict

type ReaderFailure = Literal["unavailable", "capacity", "timeout"]


class UnavailableReader(TypedDict):
    plugin_id: str
    reason: ReaderFailure
