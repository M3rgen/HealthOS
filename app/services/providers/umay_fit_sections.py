"""Unthinned columns of one stored FIT track package for bounded archive pages; CPU only.

A page holds contiguous rows ``first_index .. first_index + row_count - 1`` of the stored
method-1 arrays: no thinning, no reordering, nulls kept. A page decompresses its section once,
in bounded pieces (``fit_track_columns.pieces``), counting every column and keeping only the page's
rows, so memory follows the page, not the track. Every stored token is checked against the
method's value kinds before it is parsed.
"""

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .fit_track_columns import TrackFormatError, pieces
from .fit_tracks import EVENT_COLUMNS, LAP_COLUMNS, METHOD_VERSION, SAMPLE_COLUMNS, TIME_COLUMNS
from .garmin_track_sources import StoredTrack

# The package method a section reads; another method is not ready for these pages.
TRACK_METHOD = METHOD_VERSION

SECTION_ROWS = 2_000
SUMMARY_FIELDS = (
    "elapsed_seconds",
    "moving_seconds",
    "distance",
    "average_speed",
    "maximum_speed",
    "ascent",
    "descent",
    "bounds",
)
# ASCII unit names (docs/reference/garmin-tracks.md, "Units"); index columns have none.
UNITS = {
    "time": "s",
    "start_time": "s",
    "latitude": "deg",
    "longitude": "deg",
    "altitude": "m",
    "speed": "m/s",
    "heart_rate": "bpm",
    "distance": "m",
    "cadence": "rpm",
    "power": "W",
    "temperature": "degC",
    "elapsed_seconds": "s",
    "moving_seconds": "s",
    "average_speed": "m/s",
    "maximum_speed": "m/s",
    "average_heart_rate": "bpm",
    "maximum_heart_rate": "bpm",
}


@dataclass(frozen=True)
class SectionRows:
    """Up to ``SECTION_ROWS`` parsed rows from ``first_index``, column by column."""

    total_rows: int
    content_digest: str
    columns: dict[str, list[int | float | str | None]]
    widths: list[int]


def _blob(stored: StoredTrack, section: str) -> bytes:
    return {"samples": stored.samples, "laps": stored.laps, "events": stored.events}[section]


# Only the method's columns leave, each with its value kind: a word for ``action``, a number or
# null for every other column. A package holding anything else is refused, not passed on.
_VOCABULARY = {"samples": SAMPLE_COLUMNS, "laps": LAP_COLUMNS, "events": EVENT_COLUMNS}
# Columns a section always has (``Columns.pack`` writes its time columns even when empty).
_REQUIRED = {"samples": ("time",), "laps": ("start_time", "time"), "events": ("time",)}
# The writer's tokens: ``json.dumps`` of a finite number (an integral value as int), ``null``
# where a value is missing, and the timer words in ``action``. Lengths are bounded so a token
# is always a plain double or a small integer.
_NUMBER = r"-?(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,20})?(?:[eE][-+]?[0-9]{1,3})?"
_KINDS = {"number": f"(?:{_NUMBER}|null)", "time": _NUMBER, "action": '"(?:pause|resume)"'}
_LISTS = {
    kind: (re.compile(f"{token}(?:,{token})*"), re.compile(f"(?:,{token})+"))
    for kind, token in _KINDS.items()
}
_HEAD = re.compile(r'"([a-z_]{1,32})":\[')
_HEAD_PREFIX = re.compile(r'"[a-z_]{0,32}(?:":?)?')


@dataclass
class _Scan:
    """A strict pass over one decompressed column set: exactly ``{"name":[tokens],...}`` at
    the top level, nothing before, between or after. Every token of every row is checked; only
    the rows ``[first, stop)`` are parsed and kept."""

    section: str
    first: int
    stop: int
    names: list[str] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)
    columns: dict[str, list[int | float | str | None]] = field(default_factory=dict)
    state: str = "open"
    current: str = ""
    continuing: bool = False
    # Columns also kept whole, outside the page window (a laps read's start and end times).
    whole: frozenset[str] = frozenset()
    kept: dict[str, list[int | float | None]] = field(default_factory=dict)
    # Sees every top-level ``time`` token of the section, in order, once validated.
    watch: Callable[[list[float]], None] | None = None
    # The offsets (seconds from the origin) that still name a representable instant.
    limits: tuple[float, float] = (-math.inf, math.inf)

    def open(self, name: str) -> None:
        if name in self.totals or name not in _VOCABULARY[self.section]:
            raise TrackFormatError()
        self.names.append(name)
        self.totals[name] = 0
        self.columns[name] = []
        self.current, self.continuing = name, False

    def kind(self, name: str) -> str:
        # The writer always stores a sample's and an event's time; a lap's may be missing.
        if name == "action":
            return "action"
        return "time" if name == "time" and self.section != "laps" else "number"

    def tokens(self, chunk: str) -> None:
        """Complete tokens of the current column; a continuing chunk starts with its comma."""
        name = self.current
        first, continuing = _LISTS[self.kind(name)]
        if (continuing if self.continuing else first).fullmatch(chunk) is None:
            raise TrackFormatError()
        parts = chunk.split(",")
        if self.continuing:
            parts = parts[1:]
        if name != "action" and ("e" in chunk or "E" in chunk):
            for part in parts:
                if ("e" in part or "E" in part) and not math.isfinite(float(part)):
                    raise TrackFormatError()
        if name in self.whole:
            self.kept.setdefault(name, []).extend(json.loads(part) for part in parts)
        if name in TIME_COLUMNS:
            moments = [float(part) for part in parts if part != "null"]
            low, high = self.limits
            if moments and (min(moments) < low or max(moments) > high):
                raise TrackFormatError()
            if self.watch is not None and name == "time":
                self.watch(moments)
        index = self.totals[name]
        low, high = max(self.first, index), min(self.stop, index + len(parts))
        if low < high:
            self.columns[name].extend(
                json.loads(part) for part in parts[low - index : high - index]
            )
        self.totals[name] = index + len(parts)

    def feed(self, text: str) -> str:
        """Consume ``text``; return the unread tail that may continue in the next piece."""
        position = 0
        while True:
            if self.state in ("open", "after", "done", "head", "empty") and position == len(text):
                return ""
            if self.state == "open":
                if text[position] != "{":
                    raise TrackFormatError()
                position, self.state = position + 1, "empty"
            elif self.state in ("head", "empty"):
                if self.state == "empty" and text[position] == "}":
                    position, self.state = position + 1, "done"
                    continue
                match = _HEAD.match(text, position)
                if match is None:
                    rest = text[position:]
                    if _HEAD_PREFIX.fullmatch(rest):
                        return rest  # A column name split across pieces.
                    raise TrackFormatError()
                self.open(match.group(1))
                position, self.state = match.end(), "column"
            elif self.state == "column":
                end = text.find("]", position)
                body = text[position:] if end < 0 else text[position:end]
                if end < 0:
                    cut = body.rfind(",")
                    if cut > 0:
                        self.tokens(body[:cut])
                        self.continuing = True
                        return body[cut:]
                    return body  # Nothing complete yet: the whole body continues.
                if body or self.continuing:
                    self.tokens(body)
                position, self.state = end + 1, "after"
            elif self.state == "after":
                mark = text[position]
                if mark == ",":
                    position, self.state = position + 1, "head"
                elif mark == "}":
                    position, self.state = position + 1, "done"
                else:
                    raise TrackFormatError()
            else:  # done: nothing may follow the object.
                raise TrackFormatError()

    def finish(self) -> None:
        if self.state != "done":
            raise TrackFormatError()
        if any(name not in self.totals for name in _REQUIRED[self.section]):
            raise TrackFormatError()
        if self.section == "events" and self.totals["time"] and "action" not in self.totals:
            raise TrackFormatError()


def _scan(scan: _Scan, blob: bytes) -> str:
    """Run ``scan`` over the whole decompressed ``blob``; the digest of its text."""
    digest, carry = hashlib.sha256(), ""
    for piece in pieces(blob, whole=True):
        digest.update(piece.encode("ascii"))
        carry = scan.feed(carry + piece)
    if carry:
        raise TrackFormatError()
    scan.finish()
    return digest.hexdigest()


def _equal_lengths(scan: _Scan) -> int:
    if len(set(scan.totals.values())) > 1:
        raise TrackFormatError()
    return next(iter(scan.totals.values()), 0)


@dataclass
class _Placer:
    """The first sample row whose time is at or after each moment (else the last row): the
    track endpoint's rule (``fit_track_thinning.sample_rows``), fed by the validated stream."""

    moments: list[float]
    found: dict[float, int] = field(default_factory=dict)
    position: int = 0
    index: int = 0

    def __call__(self, times: list[float]) -> None:
        pending = self.moments
        if self.position == len(pending):
            self.index += len(times)
            return
        for moment in times:
            while self.position < len(pending) and pending[self.position] <= moment:
                self.found[pending[self.position]] = self.index
                self.position += 1
            self.index += 1

    def place(self, values: list[int | float | None], count: int) -> list[int | None]:
        return [
            None if value is None else self.found.get(float(value), count - 1) for value in values
        ]


def _lap_positions(stored: StoredTrack, laps: _Scan) -> list[tuple[str, list[int | None]]]:
    """Each lap's start and end as unthinned sample positions. The sample times come from the
    samples package's validated top-level ``time`` column only, every column of that package is
    checked, and its row count must be the stored sample count."""
    starts, ends = laps.kept.get("start_time", []), laps.kept.get("time", [])
    moments = {float(value) for value in (*starts, *ends) if value is not None}
    placer = _Placer(sorted(moments))
    samples = _Scan("samples", 0, 0, watch=placer, limits=laps.limits)
    _scan(samples, stored.samples)
    count = _equal_lengths(samples)
    if count != stored.sample_count or placer.index != count or count <= 0:
        raise TrackFormatError()
    return [("start_index", placer.place(starts, count)), ("end_index", placer.place(ends, count))]


def section_rows(
    stored: StoredTrack, section: str, first_index: int, limits: tuple[float, float]
) -> SectionRows:
    """The stored rows of one section from ``first_index``; equal-length columns are checked,
    and every time offset of the section must lie within ``limits``."""
    stop = first_index + SECTION_ROWS
    whole = frozenset({"start_time", "time"}) if section == "laps" else frozenset()
    scan = _Scan(section, first_index, stop, whole=whole, limits=limits)
    digest = _scan(scan, _blob(stored, section))
    total = _equal_lengths(scan)
    if section == "samples" and total != stored.sample_count:
        raise TrackFormatError()
    extra = _lap_positions(stored, scan) if section == "laps" and scan.names else []
    if any(len(values) != total for _, values in extra):
        raise TrackFormatError()
    columns = dict(scan.columns)
    columns.update((name, list(values[first_index:stop])) for name, values in extra)
    if extra:
        # Lap positions come from the sample times, outside the lap blob: the content digest
        # covers them too, so samples that move a lap's position end an open laps walk.
        positions = json.dumps(extra, separators=(",", ":")).encode()
        digest = hashlib.sha256(digest.encode() + b"\0" + positions).hexdigest()
    count = min(SECTION_ROWS, max(0, total - first_index))
    widths = [
        sum(len(json.dumps(values[row], allow_nan=False)) + 2 for values in columns.values())
        for row in range(count)
    ]
    return SectionRows(total, digest, columns, widths)


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]


def summary_fields(stored_summary: dict) -> dict:
    """The stored summary in a fixed order, checked: numbers or null, ``bounds`` null or four
    numbers; ``start_time`` becomes the page's time origin."""
    fields = {name: stored_summary.get(name) for name in SUMMARY_FIELDS}
    for name, value in fields.items():
        if name == "bounds":
            valid = value is None or (
                isinstance(value, list) and len(value) == 4 and all(map(_number, value))
            )
        else:
            valid = value is None or _number(value)
        if not valid:
            raise TrackFormatError()
    return fields


def section_units(names: Iterator[str] | list[str]) -> dict[str, str]:
    return {name: UNITS[name] for name in names if name in UNITS}
