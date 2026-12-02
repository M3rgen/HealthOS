"""Size, time and batching limits shared by streaming import decoders."""

from dataclasses import dataclass

CHUNK = 64 * 1024


class ImportParseError(ValueError):
    """A fixed code safe to return in an operation status."""


@dataclass(frozen=True)
class ParseLimits:
    max_uncompressed_bytes: int
    max_input_bytes: int
    max_ratio: int = 100
    max_entries: int = 10_000
    batch_records: int = 500
    batch_bytes: int = 1024 * 1024
    idle_seconds: float = 30

    def __post_init__(self) -> None:
        if (
            min(
                self.max_input_bytes,
                self.max_uncompressed_bytes,
                self.max_ratio,
                self.max_entries,
                self.batch_records,
                self.batch_bytes,
            )
            < 1
            or self.idle_seconds <= 0
        ):
            raise ValueError("invalid_parser_limits")
