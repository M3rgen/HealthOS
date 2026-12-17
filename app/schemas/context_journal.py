"""Local context journal request and response schemas."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, field_validator

type Kind = Literal["caffeine", "meal", "alcohol", "medication", "restedness", "feeling_ill"]
type Answer = Literal["value", "absent", "unknown"]
type Precision = Literal["exact", "approximate"]
LABEL_INPUT_LENGTH = 200


class ContextStatementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID4
    kind: Kind
    answer: Answer
    event_at: AwareDatetime | None = None
    window_start: AwareDatetime | None = None
    window_end: AwareDatetime | None = None
    score: StrictInt | None = None
    label_id: UUID | None = None
    precision: Precision | None = None
    timezone: str = Field(min_length=1, max_length=64)


class WithdrawInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID4
    timezone: str = Field(min_length=1, max_length=64)


class LabelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["medication"]
    name: str = Field(max_length=LABEL_INPUT_LENGTH)

    @field_validator("name", mode="before")
    @classmethod
    def private_name(cls, value: object) -> str:
        # A validation exception would retain the rejected value as its input.
        return value if isinstance(value, str) and len(value) <= LABEL_INPUT_LENGTH else ""


class ContextJournalEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: Kind
    answer: Literal["value", "absent", "unknown", "withdrawn"]
    event_at: datetime | None
    window_start: datetime | None
    window_end: datetime | None
    score: int | None
    label_id: UUID | None
    precision: Precision | None
    timezone: str
    utc_offset_minutes: int
    supersedes_id: UUID | None
    entered_at: datetime


class ContextJournalPage(BaseModel):
    start: datetime
    end: datetime
    entries: list[ContextJournalEntry]
    history: list[ContextJournalEntry]


class ContextJournalLabel(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: Literal["medication"]
    name: str
    created_at: datetime


class ContextJournalLabels(BaseModel):
    labels: list[ContextJournalLabel]
