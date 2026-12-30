"""Time limits of the recovery steps, and the fixed lines that explain why one failed."""

from __future__ import annotations

import re
import shlex
import subprocess
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

GIB = 1024**3
IO_TIMEOUT = 3600
# 23 days. PostgreSQL's statement_timeout and poll() both count milliseconds in 31 bits.
MAX_SECONDS = 2_000_000
MAX_FACTOR = 100
FACTOR_OPTION = "--time-limit-factor"


@dataclass(frozen=True)
class _Step:
    english: str
    turkish: str
    base: int
    per_gib: int = 0


# A limit is base + per_gib for each GiB started of what the step reads. Measured with 2 cores,
# a database of about 30 GiB, a dump of about 6 GiB and the application running: decryption
# 4 min, restore 93-130 min, row counts 475 s, verification 128 min and once 4 h 15 min,
# container creation 28-75 s. The rates leave at least 3.5 times the slowest of these, at that
# size and at three times it. Nothing here waits without an end.
STEPS = {
    "decrypt": _Step("decryption", "şifre çözme", IO_TIMEOUT, 600),
    "restore": _Step("database restore", "veritabanını geri yükleme", IO_TIMEOUT, 1000),
    "analyze": _Step(
        "collecting planner statistics", "planlayıcı istatistiklerini toplama", 900, 60
    ),
    "snapshot": _Step("restored row counts", "yüklenen satırların sayımı", 900, 60),
    # The same count on the live server, which runs the application meanwhile.
    "compare": _Step("live row counts", "canlı satırların sayımı", 900, 60),
    "migrate": _Step("migration", "göç", IO_TIMEOUT, 1800),
    "verify": _Step("archive verification", "arşiv doğrulaması", IO_TIMEOUT, 1800),
    "backup": _Step("replacement backup", "yeni kurtarma yedeği", IO_TIMEOUT, 1000),
    "plugins": _Step("plugin recovery", "eklenti kurtarması", IO_TIMEOUT, 1000),
    "services": _Step("service startup", "servisleri başlatma", IO_TIMEOUT),
    "helper": _Step("recovery helper command", "kurtarma yardımcı komutu", IO_TIMEOUT),
    "query": _Step("database query", "veritabanı sorgusu", 900),
    # Docker needs 30-75 s after heavy writes, whatever the size of the database.
    "create": _Step("container creation", "kap oluşturma", 300),
    "ready": _Step("PostgreSQL startup", "PostgreSQL açılışı", 90),
}


class Explained(ValueError):
    """A failure with fixed bilingual lines for the operator's terminal.

    The lines hold step names, limits, counts, sizes and the operator's own spool path. Never
    put a secret, a record, a query or a child's output in one.
    """

    def __init__(self, *lines: str) -> None:
        super().__init__(lines[0] if lines else "")
        self.lines = lines


class StepTimeout(Explained):
    def __init__(self, limit: StepLimit, *notes: str) -> None:
        step = STEPS[limit.step]
        lines = [
            f"Time limit reached: {step.english} did not finish in {limit.seconds} s / "
            f"Süre sınırı aşıldı: {step.turkish} {limit.seconds} saniyede bitmedi"
        ]
        if limit.adjustable:
            lines.append(
                f"Raise the limits with {FACTOR_OPTION} / Sınırları {FACTOR_OPTION} ile yükseltin"
            )
        super().__init__(*lines, *notes)


class SpaceShort(Explained):
    """Free space below the reserve; the spool's own path is added where it is known."""

    def __init__(self, needed: int, free: int, *, docker: bool = False) -> None:
        self.needed, self.free, self.docker = needed, free, docker
        super().__init__(*self.describe(None))

    def describe(self, spool: Path | None) -> tuple[str, ...]:
        needed, free = (f"{size / GIB:.2f} GiB" for size in (self.needed, self.free))
        if self.docker:
            place = ("Docker storage", "Docker depolaması")
        else:
            path = "" if spool is None else " " + shlex.quote(str(spool))
            place = (f"Spool directory{path}", f"Geçici dosya klasörü{path}")
        line = (
            f"{place[0]}: {needed} needed, {free} free / "
            f"{place[1]}: {needed.replace('.', ',')} gerekli, {free.replace('.', ',')} boş"
        )
        return (line,) if self.docker else (line, SPOOL_HINT)


SPOOL_HINT = (
    "Choose a directory on a larger disk with --spool-dir / "
    "Daha büyük bir diskteki bir klasörü --spool-dir ile seçin"
)


@dataclass(frozen=True)
class StepLimit:
    step: str
    seconds: int
    adjustable: bool = True

    @contextmanager
    def enforce(self) -> Iterator[None]:
        """Name this step when a child ran into its limit, not a shorter one inside it."""
        try:
            yield
        except subprocess.TimeoutExpired as exc:
            if exc.timeout < self.seconds:
                raise
            # The original carries the command and its output.
            raise StepTimeout(self) from None


def step_limit(step: str, size: int = 0, factor: int = 1) -> StepLimit:
    rule = STEPS[step]
    seconds = factor * (rule.base + rule.per_gib * (-(-size // GIB)))
    return StepLimit(step, min(seconds, MAX_SECONDS))


def explain(exc: BaseException | None, spool: Path | None = None) -> list[str]:
    """The fixed lines of a failure and of the failures it was raised from."""
    lines: list[str] = []
    while exc is not None:
        found: tuple[str, ...] = ()
        if isinstance(exc, SpaceShort):
            found = exc.describe(spool)
        elif isinstance(exc, Explained):
            found = exc.lines
        elif isinstance(exc, subprocess.TimeoutExpired):
            seconds = int(exc.timeout)
            found = (
                f"Time limit reached: a short command did not finish in {seconds} s / "
                f"Süre sınırı aşıldı: kısa bir komut {seconds} saniyede bitmedi",
            )
        lines.extend(line for line in found if line not in lines)
        exc = exc.__cause__
    return lines


# `healthos verify` writes one line per error to stderr (app/services/archive and
# app/services/identities). Only the names below may leave it: a line is matched from its start
# and stands for a fixed name, never for text of its own.
PROVIDER_LIMIT = 10  # provider_verification._DIAGNOSTIC_LIMIT
_PROVIDER_ERROR = re.compile(
    "(Garmin|Apple|Plugin/Eklenti) "
    "(exchange-placeholder|body-missing|body-digest|record-digest|historical-text|reader-limit"
    "|chunk-owner|chunk-ordinal|chunk-digest|stream-receipt|stream-digest|legacy-evidence)"
    " #[0-9]{1,18}"
)
_RAW_ID = "[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"  # a raw row is named by its UUID
_ERROR_NAMES = tuple(
    (re.compile(pattern), name)
    for pattern, name in (
        ("payload hash mismatch: ", "payload hash mismatch"),
        ("version payload hash mismatch: ", "version payload hash mismatch"),
        ("(version )?payload holds historical text this version refuses", "historical text"),
        ("(version )?payload nests deeper than this reader's limit", "reader limit"),
        ("version numbers not contiguous for raw row ", "version numbers not contiguous"),
        (r"history id \d+ does not match its record's key", "history key mismatch"),
        (r"history id \d+ has no current row", "history without a current row"),
        ("more than one current version: ", "more than one current version"),
        (rf"(current version|version \d+) of raw row {_RAW_ID} repeats", "repeated version"),
        (r"stored Google response \d+ no longer matches", "Google response digest"),
        ("signed webhook body of batch ", "webhook body digest"),
        (r"[a-z_]+ .{1,80} refers to a missing Google response", "missing Google response"),
        ("civil-day index", "civil-day index"),
        ("damaged schema: ", "damaged schema"),
        ("the database is at revision ", "database revision"),
        ("(protective (trigger|function)|unexpected trigger) ", "protective trigger"),
        ("(guarded table|constraint|unexpected constraint|rule|analytics view) ", "guarded schema"),
        ("identity alias ", "identity alias"),
        (
            rf"(supersession of raw row|raw row {_RAW_ID} has an identity-merged)",
            "supersession link",
        ),
        ("(source chains?|raw_source_devices|the agreement counts) of ", "source chain"),
        (r"\d+ raw row\(s\) of .{1,80} hold payloads of more than one source", "mixed sources"),
        ("sync error: ", "sync error"),
    )
)


# The Docker client writes its own errors where the program's error output arrives.
DOCKER_ERROR = (
    "(Error response from daemon: |OCI runtime exec failed: |Cannot connect to the Docker daemon "
    "|failed to connect to the docker API |error during connect: )"
)
_DOCKER_LINE = re.compile(DOCKER_ERROR)


class ErrorLines:
    """Read a child's error output line by line and keep none of it; count what has no name."""

    def __init__(self) -> None:
        self.unknown = 0

    def known(self, line: str) -> bool:
        raise NotImplementedError

    def add(self, raw: bytes) -> None:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line and not self.known(line):
            self.unknown += 1

    def hidden(self) -> list[str]:
        if not self.unknown:
            return []
        return [f"Unrecognized lines, not shown / Tanınmayan, gösterilmeyen satır: {self.unknown}"]


class VerifyErrors(ErrorLines):
    """Count the error lines of `healthos verify` by name."""

    def __init__(self) -> None:
        super().__init__()
        self.names: Counter[str] = Counter()
        self.docker = False

    def known(self, line: str) -> bool:
        if line.startswith("note: "):
            return True
        if _DOCKER_LINE.match(line):
            self.docker = True
            return True
        if (provider := _PROVIDER_ERROR.fullmatch(line)) is not None:
            self.names[f"{provider[1]} {provider[2]}"] += 1
            return True
        for pattern, name in _ERROR_NAMES:
            if pattern.match(line):
                self.names[name] += 1
                return True
        return False

    def lines(self) -> list[str]:
        found = [f"{name}: {count}" for name, count in self.names.items()]
        for family in ("Garmin", "Apple", "Plugin/Eklenti"):
            if (
                sum(count for name, count in self.names.items() if name.startswith(family + " "))
                >= PROVIDER_LIMIT
            ):
                found.append(
                    f"{family}: only the first {PROVIDER_LIMIT} errors are named / "
                    f"yalnız ilk {PROVIDER_LIMIT} hatanın türü yazılır"
                )
        return found + self.hidden()
