"""Private, installation-bound positions for bounded archive listings and bytes."""

import base64
import binascii
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import cache
from re import fullmatch
from typing import Annotated, Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)
from sqlalchemy.engine import make_url

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import Settings
from app.core.normalization import canonical_json

CHUNK_BYTES = 24_576
PAGE_BYTES = 65_536
OFFSET_LIMIT = 1_000_000
_TOKEN_LIMIT = 2_048
_PREFIX = "ap1."
_PURPOSE = b"healthos/umay/archive-cursor/1"
_EVIDENCE_PURPOSE = b"healthos/umay/archive-evidence/1"
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type NativeType = Annotated[str, Field(min_length=1, max_length=128)]
type Ordinal = Annotated[int, Field(ge=1, le=2**63 - 1)]
type Channel = Literal["google", "garmin", "fit", "apple", "demo", "manual", "plugin"]


class ArchiveRefusal(Exception):
    """Fixed wire code for a bounded archive refusal."""


def page_size(page: dict) -> int:
    return len(json.dumps(page, ensure_ascii=False, allow_nan=False).encode())


def checked_page(page: dict) -> dict:
    if page_size(page) > PAGE_BYTES:
        raise ArchiveRefusal("response_budget_exceeded")
    return page


class StreamOrder(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    provider: Channel
    data_type: NativeType


class RecordOrder(StreamOrder):
    start: AwareDatetime | None
    id: UUID | Ordinal
    source_day: date | None = Field(default=None, exclude_if=lambda value: value is None)

    plugin_store: Literal["native", "legacy"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_channel_id(self) -> "RecordOrder":
        direct = self.provider in ("garmin", "apple")
        if direct != (type(self.id) is int):
            raise ValueError("Invalid archive identifier for this channel")
        if (self.provider == "plugin") != (self.plugin_store is not None):
            raise ValueError("Invalid archive store for this channel")
        if self.source_day is not None and (self.provider != "garmin" or self.start is not None):
            raise ValueError("Invalid archive civil position")
        return self

    @field_validator("start")
    @classmethod
    def normalize_start(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class _Position(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    version: Literal[1] = 1
    query: Digest
    revision: Digest


class InventoryPosition(_Position):
    mode: Literal["inventory"] = "inventory"
    last: StreamOrder
    ordinal: Ordinal
    today: date


class RecordsPosition(_Position):
    mode: Literal["records"] = "records"
    last: RecordOrder
    ordinal: Ordinal


PROTECTED_WITNESS = "protected/1"


class BytesPosition(_Position):
    mode: Literal["bytes"] = "bytes"
    target: RecordOrder
    payload_hash: Digest
    byte_version: Literal[1] = 1
    content_sha256: Digest
    total_bytes: Ordinal
    byte_offset: Annotated[int, Field(ge=0, le=2**63 - 1)]
    # Present only when the target's public ID is a keyed witness; a clean position keeps
    # the earlier serialization byte for byte.
    witness: Literal["protected/1"] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_witness(self, handler: SerializerFunctionWrapHandler) -> dict:
        data = handler(self)
        if data.get("witness") is None:
            data.pop("witness", None)
        return data


class SectionPosition(_Position):
    """The next rows of one track section of one FIT file (P12a).

    ``content_digest`` is the SHA-256 of the decompressed section text, so a recompressed but
    equal package continues; the digest and the anchor's version never appear on the wire."""

    mode: Literal["section"] = "section"
    anchor: RecordOrder
    payload_hash: Digest
    section: Literal["samples", "laps", "events"]
    method_version: Ordinal
    content_digest: Digest
    next_index: Ordinal
    total_rows: Ordinal
    workout: RecordOrder | None = Field(default=None, exclude_if=lambda value: value is None)


type Position = InventoryPosition | RecordsPosition | BytesPosition | SectionPosition
_POSITIONS = TypeAdapter(Annotated[Position, Field(discriminator="mode")])


def _urlsafe(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _namespace(settings: Settings) -> bytes:
    url = make_url(settings.database_url)
    return hashlib.sha256(
        canonical_json([url.get_backend_name(), url.host, url.port, url.database]).encode()
    ).digest()


# Loopback development without a UI token uses one OS-random key per process.
@cache
def _development_material(_process: int) -> bytes:
    return os.urandom(32)


def _input_material(settings: Settings) -> bytes:
    token = settings.app_ui_token
    if token is not None:
        if not isinstance(token, str) or fullmatch(r"[\x21-\x7e]{32,512}", token) is None:
            raise ValueError("Invalid archive key material")
        return token.encode("utf-8")
    if settings.production or settings.app_host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("Missing archive key material")
    material = _development_material(os.getpid())
    if type(material) is not bytes or len(material) != 32:
        raise ValueError("Invalid archive key material")
    return material


def archive_evidence(settings: Settings) -> ArchiveEvidence:
    try:
        material = _input_material(settings)
        key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=_namespace(settings), info=_EVIDENCE_PURPOSE
        ).derive(material)
        return ArchiveEvidence(key)
    except Exception:
        raise ArchiveRefusal("archive_record_unavailable") from None


@dataclass(frozen=True)
class ArchiveCipher:
    cipher: AESGCM
    aad: bytes

    @classmethod
    def from_settings(cls, settings: Settings) -> "ArchiveCipher":
        material = _input_material(settings)
        if settings.app_ui_token:
            material = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_PURPOSE).derive(
                material
            )
        return cls(AESGCM(material), _PURPOSE + b"\0" + _namespace(settings))

    def seal(self, position: Position) -> str:
        nonce = os.urandom(12)
        sealed = self.cipher.encrypt(nonce, position.model_dump_json().encode(), self.aad)
        result = _PREFIX + _urlsafe(nonce + sealed)
        if len(result) > _TOKEN_LIMIT:
            raise ArchiveRefusal("response_budget_exceeded")
        return result

    def open(self, value: str) -> Position:
        try:
            if len(value) > _TOKEN_LIMIT or not value.startswith(_PREFIX):
                raise ValueError
            encoded = value[len(_PREFIX) :]
            packed = base64.b64decode(encoded + "=" * (-len(encoded) % 4), b"-_", validate=True)
            if len(packed) < 28 or _urlsafe(packed) != encoded:
                raise ValueError
            decoded = self.cipher.decrypt(packed[:12], packed[12:], self.aad)
            position = _POSITIONS.validate_json(decoded)
            self._validate_position(position, decoded)
            return position
        except (ValueError, binascii.Error, InvalidTag, OverflowError):
            raise ArchiveRefusal("invalid_cursor") from None

    @staticmethod
    def _validate_position(position: Position, decoded: bytes) -> None:
        # Only the canonical structure emitted by this version is accepted.
        if position.model_dump_json().encode() != decoded:
            raise ValueError
        if isinstance(position, BytesPosition):
            if position.byte_offset >= position.total_bytes or position.byte_offset % CHUNK_BYTES:
                raise ValueError
        if isinstance(position, SectionPosition) and position.next_index >= position.total_rows:
            raise ValueError

    @staticmethod
    def sealed_length(position: Position) -> int:
        """The length ``seal`` gives this position, without sealing it."""
        return len(_PREFIX) + len(_urlsafe(bytes(28 + len(position.model_dump_json().encode()))))


def open_cursor(settings: Settings, cursor: str | None) -> tuple[ArchiveCipher, Position | None]:
    try:
        cipher = ArchiveCipher.from_settings(settings)
    except Exception:
        code = "invalid_cursor" if cursor is not None else "archive_record_unavailable"
        raise ArchiveRefusal(code) from None
    return cipher, cipher.open(cursor) if cursor else None
