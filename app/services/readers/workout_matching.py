"""Identify relayed workout copies for the shared workout placement pipeline."""

from collections.abc import Sequence

from app.core.plugin_types import SourceCandidate, SourceSelection

from .plugin_reading import candidate_key, ordered_candidates


def _same_workout(left: SourceCandidate, right: SourceCandidate) -> bool:
    a, b = left.start_time, left.end_time
    c, d = right.start_time, right.end_time
    if a is None or b is None or c is None or d is None:
        return False
    shorter = min(b - a, d - c).total_seconds()
    return (min(b, d) - max(a, c)).total_seconds() >= shorter / 2 > 0


def match_workout_copies(
    candidates: Sequence[SourceCandidate], source: str, secondary: str, preferred: str
) -> SourceSelection:
    """Match one platform's archives at half the duration of the shorter workout."""
    originals = [
        item
        for item in ordered_candidates(candidates)
        if (item.source, item.provider) == (source, preferred)
    ]
    holders = {}
    for item in candidates:
        if (item.source, item.provider) == (source, secondary):
            match = next((other for other in originals if _same_workout(item, other)), None)
            if match is not None:
                holders[candidate_key(item)] = candidate_key(match)
    return SourceSelection(
        tuple(key for item in candidates if (key := candidate_key(item)) not in holders),
        tuple(holders),
        tuple(holders.items()),
    )
