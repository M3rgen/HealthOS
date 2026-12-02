"""Authenticated receiver status and safe progress wire fields."""

from datetime import datetime
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

type Count = Annotated[int, Field(ge=0, lt=2**63)]
type OperationIdentity = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
]
type Stage = Literal["transfer", "processing", "complete", "failed", "cancelled"]


class ExtensionView(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", from_attributes=True)


class ImportSummaryView(ExtensionView):
    status: Literal["complete", "partial"]
    records: Count
    new: Count
    rows: Count
    skipped: Count
    invalid: Count


class ProgressView(ExtensionView):
    operation_id: OperationIdentity
    stage: Stage
    completed: Count
    total: Count | None = None
    summary: ImportSummaryView | None = None


class ImportReceiptView(ExtensionView):
    operation_id: OperationIdentity
    stage: Stage | None = None
    completed: Count | None = None
    total: Count | None = None
    status: Literal["pending", "running", "succeeded", "failed", "incomplete"]
    bytes_read: Count
    records_read: Count
    failed: bool
    error_code: (
        Literal[
            "import_stalled",
            "import_lease_expired",
            "incomplete_import",
            "import_lease_lost",
            "import_failed",
        ]
        | None
    ) = None


class ReceiverSource(ExtensionView):
    plugin_id: str = Field(max_length=32)
    provider: str = Field(max_length=128)
    source_code: str = Field(max_length=128)
    key_prefix: str = Field(max_length=128)
    first_import: datetime | None = None
    last_import: datetime | None = None
    last_data: datetime | None = None
    channels: tuple[str, ...] = Field(default=(), max_length=128)
    record_counts: dict[str, Count] = Field(default_factory=dict, max_length=128)


class OperatorStatusFields(TypedDict):
    installed: bool
    active: bool
    handler_enabled: bool
    public_grant: bool
    ingress_verified: bool
    token_present: bool
    imports: list[dict]


class ReceiverSnapshot(ExtensionView):
    installed: bool
    active: bool
    handler_enabled: bool
    public_grant: bool
    ingress_verified: bool
    token_present: bool
    imports: list[ImportReceiptView] = Field(max_length=10)
    current_import: ProgressView | None
    sources: list[ReceiverSource] = Field(max_length=256)
