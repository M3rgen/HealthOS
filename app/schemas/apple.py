"""Response schemas for the private Apple export routes."""

from typing import TypedDict


class ApplePreviousUpload(TypedDict):
    import_id: int
    started_at: str | None
    count: int


class ApplePackage(TypedDict):
    sha256: str
    byte_size: int
    format: str
    member_list: str
    member_count: int | None
    members_listed: int
    skipped_members: dict[str, int]
    previous: ApplePreviousUpload | None


class ApplePackageMember(TypedDict):
    name: str
    kind: str
    compressed_size: int
    uncompressed_size: int


class ApplePackagePage(TypedDict):
    import_id: int
    status: str
    package: ApplePackage
    members: list[ApplePackageMember]
    offset: int
    limit: int


class AppleImportRow(TypedDict):
    id: int
    channel: str
    origin: str
    status: str
    filename: str | None
    started_at: str | None
    finished_at: str | None
    bytes_read: int
    records_read: int
    records_new: int
    rows_written: int
    export_date: str | None
    error: str | None
    summary: dict
    package: ApplePackage | None


class AppleProgress(TypedDict):
    import_id: int
    origin: str
    filename: str | None
    started_at: str | None
    bytes_read: int
    xml_bytes: int
    records_read: int
    records_new: int
    rows_written: int
    format: str | None
    export_date: str | None


class AppleReceiverRow(TypedDict):
    status: str
    finished_at: str | None
    error: str | None
    summary: dict[str, int]


class AppleStatus(TypedDict):
    running: AppleProgress | None
    imports: list[AppleImportRow]
    receiver: list[AppleReceiverRow]
    pending_payloads: int
