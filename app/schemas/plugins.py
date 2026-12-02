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


class PluginAuditEntry(TypedDict):
    id: str
    operation_id: str | None
    plugin_id: str | None
    actor_category: str
    action: str
    result: str
    version: str | None
    archive_sha256: str | None
    old_state: str | None
    new_state: str | None
    error_code: str | None
    changed_keys: list[str]
    created_at: str


class PluginSettingsResponse(TypedDict):
    schema_version: int
    generation: int
    values: dict
    secrets_present: dict[str, bool]


class PluginCatalogStatus(TypedDict):
    registry_identity: str
    generation: int
    digest: str
    generated_at: str
    verified_at: str
    stale: bool


class PluginImportStatus(TypedDict):
    id: str
    status: Literal["pending", "running", "succeeded", "failed", "incomplete"]
    bytes_read: int
    records_read: int
    error_code: str | None
    started_at: str
    finished_at: str | None
