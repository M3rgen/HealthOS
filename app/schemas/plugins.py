"""Value-free management responses; settings never include secret values."""

from typing import Literal, NotRequired, TypedDict


class PluginStatus(TypedDict):
    id: str
    desired_version: str | None
    current_version: str | None
    enabled: bool
    state: Literal[
        "staged",
        "migrating",
        "pending_restart",
        "starting",
        "active",
        "disabled",
        "failed",
        "removed",
    ]
    generation: int
    operation_id: str | None
    error_code: str | None
    source_status: NotRequired[Literal["off", "ok"]]


class ShareDetails(TypedDict):
    repository: str
    tag: str
    version: str


class DevelopmentStatus(TypedDict):
    id: str
    version: str
    generation: int
    archive_sha256: str
    share: NotRequired[ShareDetails]


class PluginOperationStatus(TypedDict):
    id: str
    plugin_id: str
    action: str
    stage: str
    status: Literal["pending", "running", "succeeded", "failed", "cancelled", "incomplete"]
    desired_generation: int
    error_code: str | None
    created_at: str
    finished_at: str | None


class PluginSettingsResponse(TypedDict):
    schema_version: int
    generation: int
    values: dict
    secrets_present: dict[str, bool]
