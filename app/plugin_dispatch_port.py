"""Host-facing access to the shared plugin callback port."""

from app.core.plugin_dispatch_port import (
    BrokerContext,
    Dispatch,
    InProcessDispatch,
    ReaderResult,
    ReaderSlot,
    ReplayUnit,
    WorkoutPolicySlot,
    dispatch_for,
)

__all__ = [
    "BrokerContext",
    "Dispatch",
    "InProcessDispatch",
    "ReaderResult",
    "ReaderSlot",
    "ReplayUnit",
    "WorkoutPolicySlot",
    "dispatch_for",
]
