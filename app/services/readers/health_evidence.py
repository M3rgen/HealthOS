"""Evidence captured alongside core daily observations, before source resolution."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from re import fullmatch
from typing import cast
from uuid import UUID

from app.core.plugin_evidence_codec import (
    Evidence,
    WireError,
    binary64,
    encode_json,
    evidence_for,
    number_atom,
    read_schema,
)
from app.core.plugin_evidence_codec import (
    canonical_digest as digest,
)
from app.core.plugin_evidence_codec import (
    instant_text as instant,
)
from app.core.plugin_health_contract import (
    DailyDefinition,
    DailyMetric,
    DailyUnit,
    ReaderOrigin,
    ReaderSelection,
    check_measure,
    reader_witness,
)
from app.core.plugin_types import LegacySourceBinding
from app.core.providers import DEMO, PROVIDERS, known_source

MAX_SLEEP_SESSIONS = 256
canonical_bytes = encode_json


@dataclass(frozen=True, slots=True)
class VerifiedDailyReader:
    """The registration binding and release digest verified by the caller on the host."""

    binding: LegacySourceBinding
    reader_id: str
    release_digest: str


@dataclass(frozen=True, slots=True)
class ReaderDailyValue:
    day: date
    metric: DailyMetric
    unit: DailyUnit
    definition: DailyDefinition | None
    value: int | float


def build_reader_evidence(
    origin: ReaderOrigin, observation: ReaderDailyValue, *, registration: VerifiedDailyReader
) -> tuple[ReaderSelection, Evidence]:
    """Bind a winning daily observation to its verified host registration."""
    owner, source, provider = (
        registration.binding.plugin_id,
        registration.binding.source_code,
        registration.binding.provider,
    )
    if (origin.plugin_id, origin.reader_id, origin.release_digest) != (
        owner,
        registration.reader_id,
        registration.release_digest,
    ):
        raise WireError("invalid_wire")
    selected = ReaderSelection(
        source if known_source(source) else "OTHER." + digest("source", source)[:16],
        provider
        if provider in (*PROVIDERS, DEMO)
        else "OTHER." + digest("provider", provider)[:16],
        origin,
    )
    metric = read_schema(DailyMetric, observation.metric)
    check_measure(metric, observation.unit, observation.definition, selected)
    witness = reader_witness(
        origin,
        observation.day.isoformat(),
        metric,
        observation.unit,
        observation.definition,
        binary64(observation.value),
    )
    return selected, evidence_for((witness,))


def raw_reference(archive: str, identifier: int | UUID | None, sha: str | None) -> str | None:
    if identifier is None or sha is None or fullmatch(r"[0-9a-f]{64}", sha) is None:
        return None
    return f"raw.{archive}.{identifier}.{sha}"


def _atom(value: object) -> object:
    if isinstance(value, Decimal):
        return number_atom(float(value))
    if type(value) in (int, float):
        return number_atom(cast(int | float, value))
    return value


def projection_id(
    archive: str,
    kind: str,
    identifier: UUID,
    fields: tuple[tuple[str, object], ...],
    *times: datetime,
) -> str:
    key = str(identifier)
    version = digest(
        "projection",
        [
            archive,
            kind,
            key,
            [(name, _atom(value)) for name, value in fields],
            list(map(instant, times)),
        ],
    )
    return f"projection.{archive}.{kind}.{key}.{version}"


@dataclass(frozen=True)
class InputEvidence:
    method_version: str
    ids: tuple[str, ...]
    validation_branch: str | None = None
    platform: str | None = field(default=None, repr=False)
    definition: DailyDefinition | None = None

    @classmethod
    def single(
        cls,
        method: str,
        identifier: str | None,
        *,
        platform: str | None = None,
        definition: DailyDefinition | None = None,
    ) -> "InputEvidence":
        return cls(
            method,
            (identifier,) if identifier is not None else (),
            platform=platform,
            definition=definition,
        )


@dataclass(frozen=True)
class SleepInput:
    start: datetime
    end: datetime
    value: float | None
    assumptions: tuple[str, ...]
    evidence: InputEvidence


@dataclass
class ArchiveTrace:
    """Retain only evidence needed to identify any winner from this archive."""

    scalars: dict[tuple[date, str, str], InputEvidence] = field(default_factory=dict)
    sleeps: dict[tuple[date, str], list[SleepInput]] = field(default_factory=dict)

    def add_sleep(self, day: date, source: str, item: SleepInput) -> None:
        group = self.sleeps.setdefault((day, source), [])
        # One extra row proves a winning group exceeds the delivery limit. The
        # reader still evaluates all its inputs, including day-invalidating ones.
        if len(group) <= MAX_SLEEP_SESSIONS:
            group.append(item)


def evidence_summary(ids: tuple[str, ...]) -> dict:
    evidence = evidence_for(ids)
    return {
        "ids": evidence.ids,
        "count": evidence.count,
        "digest": evidence.digest,
        "complete": evidence.complete,
    }
