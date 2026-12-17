"""Bounded, process-local storage of immutable dashboard explanations."""

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from secrets import token_hex
from threading import Lock
from time import monotonic

from app.schemas.dashboard_explanation import DashboardExplanation, ExplanationAlternative, Metric

BOARD_TTL = 300
MAX_BOARDS = 16
MAX_BOARD_BYTES = 32 * 1024 * 1024
PAGE_SIZE = 16
CAPTURE_UNAVAILABLE = "capture_unavailable"


class ExplanationRefusal(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class FrozenCell:
    header: bytes
    alternatives: tuple[bytes, ...]

    def page(self, offset: int) -> DashboardExplanation:
        total = len(self.alternatives)
        alternatives = tuple(
            ExplanationAlternative.model_validate_json(item)
            for item in self.alternatives[offset : offset + PAGE_SIZE]
        )
        following = offset + len(alternatives)
        return DashboardExplanation.model_validate_json(self.header).model_copy(
            update={
                "alternatives": alternatives,
                "next_offset": following if following < total else None,
            }
        )


@dataclass(frozen=True)
class FrozenBoard:
    timezone: str
    selection: str
    cells: Mapping[tuple[date, Metric], FrozenCell]
    size: int


@dataclass(frozen=True)
class Entry:
    owner: str
    expires: float
    board: FrozenBoard


@dataclass(frozen=True)
class CellLookup:
    day: date
    timezone: str
    metric: Metric
    selection: str
    offset: int


class ExplanationCache:
    def __init__(
        self, clock: Callable[[], float] = monotonic, reference: Callable[[], str] | None = None
    ) -> None:
        self._clock = clock
        self._reference = reference or (lambda: token_hex(16))
        self._entries: OrderedDict[str, Entry] = OrderedDict()
        self._size = 0
        self._lock = Lock()

    def _remove(self, reference: str) -> None:
        self._size -= self._entries.pop(reference).board.size

    def _expire(self, now: float) -> None:
        for reference, entry in tuple(self._entries.items()):
            if entry.expires <= now:
                self._remove(reference)

    def publish(self, owner: str, board: FrozenBoard) -> str:
        if board.size > MAX_BOARD_BYTES:
            return CAPTURE_UNAVAILABLE
        with self._lock:
            now = self._clock()
            self._expire(now)
            reference = self._reference()
            if reference in self._entries:
                return CAPTURE_UNAVAILABLE
            while self._entries and (
                len(self._entries) >= MAX_BOARDS or self._size + board.size > MAX_BOARD_BYTES
            ):
                self._remove(next(iter(self._entries)))
            self._entries[reference] = Entry(owner, now + BOARD_TTL, board)
            self._size += board.size
            return reference

    def read(self, owner: str | None, reference: str, query: CellLookup) -> DashboardExplanation:
        with self._lock:
            self._expire(self._clock())
            entry = self._entries.get(reference)
            if entry is None or entry.owner != owner:
                raise ExplanationRefusal(410, "board_unavailable")
            board = entry.board
            cell = board.cells.get((query.day, query.metric))
            if cell is None or (board.timezone, board.selection) != (
                query.timezone,
                query.selection,
            ):
                raise ExplanationRefusal(409, "displayed_selection_changed")
            if query.offset and query.offset >= len(cell.alternatives):
                raise ExplanationRefusal(422, "invalid_page")
            self._entries.move_to_end(reference)
        return cell.page(query.offset)
