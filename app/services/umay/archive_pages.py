"""Pack the explicit bounded archive protocol within one repeatable read."""

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from re import fullmatch
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE
from app.core.timeutil import as_utc, iana_zone
from app.db.archive_projection import ArchiveBytes, InvalidArchiveJSON, fit_scalar_value
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.identity_queries import plan_each_query
from app.services.interpretation import ARCHIVE_PROTOCOL, ArchiveQuery
from app.services.providers import manual_witness, sample_witness
from app.services.readers import raw_reference

from .archive_cursor import (
    CHUNK_BYTES,
    OFFSET_LIMIT,
    PAGE_BYTES,
    PROTECTED_WITNESS,
    ArchiveCipher,
    ArchiveRefusal,
    BytesPosition,
    InventoryPosition,
    Position,
    RecordsPosition,
    archive_evidence,
)
from .archive_fit import device_admission, device_labels
from .archive_rows import (
    ArchivePlan,
    ArchiveRecord,
    ArchiveStream,
    candidates,
    instant_text,
    metric_aliases,
    target_row,
)
from .archive_sections import read_section


def archive_refusal(code: str) -> dict:
    return {"archive_protocol": ARCHIVE_PROTOCOL, "error": "archive_page_refused", "code": code}


def _size(page: dict) -> int:
    return len(json.dumps(page, ensure_ascii=False, allow_nan=False).encode())


@dataclass(frozen=True)
class _PageRead:
    plan: ArchivePlan
    cipher: ArchiveCipher
    fingerprint: str
    revision: str
    position: Position | None
    signer: ArchiveEvidence | None = None
    labels: Mapping[UUID, str] = field(default_factory=dict)

    @property
    def changed(self) -> str:
        return "stale_cursor" if self.position is not None else "inputs_changed_retry"

    def envelope(self, scope: dict) -> dict:
        query = self.plan.query
        page = {
            "archive_protocol": ARCHIVE_PROTOCOL,
            "action": query.action,
            "timezone": query.timezone,
            "provider": query.provider,
            "data_type": query.data_type,
            "provider_scope": scope,
            "next_offset": None,
            "next_cursor": None,
        }
        if query.type_match is not None:
            page["type_match"] = query.type_match
        if query.action == "inventory":
            today = (
                self.position.today
                if isinstance(self.position, InventoryPosition)
                else datetime.now(ZoneInfo(query.timezone)).date()
            )
            return page | {"today": today.isoformat(), "streams": []}
        return page | {
            "date_basis": query.date_basis or "source",
            "start_date": query.start_date.isoformat() if query.start_date else None,
            "end_date": query.end_date.isoformat() if query.end_date else None,
            "records": [],
        }

    def list_cursor(self, row: ArchiveStream | ArchiveRecord, ordinal: int, envelope: dict) -> dict:
        if isinstance(row, ArchiveStream):
            position = InventoryPosition(
                query=self.fingerprint,
                revision=self.revision,
                ordinal=ordinal,
                last=row.order,
                today=datetime.fromisoformat(envelope["today"]).date(),
            )
        else:
            position = RecordsPosition(
                query=self.fingerprint,
                revision=self.revision,
                ordinal=ordinal,
                last=row.order,
            )
        return {
            "next_offset": ordinal if ordinal <= OFFSET_LIMIT else None,
            "next_cursor": self.cipher.seal(position),
        }


async def read_archive_pages(
    sessions: SessionFactory, query: ArchiveQuery, settings: Settings
) -> dict:
    try:
        if query.section is not None:
            # Dispatched before any list plan: list reads never carry a section anchor.
            return await read_section(sessions, query, settings)
        cipher = _cipher(settings, query.cursor is not None)
        position = cipher.open(query.cursor) if query.cursor else None
        fingerprint = ArchivePlan.query_fingerprint(query)
        if position is not None and position.query != fingerprint:
            raise ArchiveRefusal("cursor_query_mismatch")
        if (
            isinstance(position, (InventoryPosition, RecordsPosition))
            and position.mode != query.action
        ):
            raise ArchiveRefusal("cursor_query_mismatch")
        if isinstance(position, BytesPosition) and query.action != "records":
            raise ArchiveRefusal("cursor_query_mismatch")
        signer = _page_evidence(query, settings)
        plan = ArchivePlan.from_query(query, signer=signer)
        async with (
            sessions() as session,
            database(session).readonly(session, repeatable=True),
            database(session).private_sql(session),
        ):
            await plan_each_query(session)
            plan = await plan.with_ownership(session)
            revision = await plan.revision(session)
            if position is not None and position.revision != revision:
                raise ArchiveRefusal("stale_cursor")
            read = _PageRead(plan, cipher, fingerprint, revision, position, signer)
            scope = plan.scope()
            if _size(scope) > 2048:
                raise ArchiveRefusal("response_budget_exceeded")
            page = read.envelope(scope)
            if isinstance(position, BytesPosition):
                page["records"] = [await _chunk(session, read, position)]
                return _checked_page(page)
            return await _list_page(session, read, page)
    except ArchiveRefusal as exc:
        return archive_refusal(exc.args[0])


def _cipher(settings: Settings, continuing: bool) -> ArchiveCipher:
    try:
        return ArchiveCipher.from_settings(settings)
    except Exception:
        raise ArchiveRefusal(
            "invalid_cursor" if continuing else "archive_record_unavailable"
        ) from None


def _page_evidence(query: ArchiveQuery, settings: Settings) -> ArchiveEvidence | None:
    if query.provider in ("manual", "demo"):
        return None
    if query.provider == "google":
        # A Google page carries no protected tag, but its bodies hold the whole source
        # description: without the evidence key it refuses like every keyed read (round 13).
        archive_evidence(settings)
        return None
    try:
        return archive_evidence(settings)
    except ArchiveRefusal:
        if query.provider in ("apple", "garmin", "fit"):
            # Decide after admission whether the direct projection needs a protected tag.
            return None
        raise


def _checked_page(page: dict) -> dict:
    if _size(page) > PAGE_BYTES:
        raise ArchiveRefusal("response_budget_exceeded")
    return page


def _stream(row: ArchiveStream, widened: bool) -> dict:
    if row.apple_unsafe:
        raise ArchiveRefusal("archive_record_unavailable")
    item = {
        "provider": row.order.provider,
        "data_type": row.order.data_type,
        "count": row.count,
        "first": instant_text(row.first),
        "last": instant_text(row.last),
        "undated_count": row.undated_count,
    }
    if row.order.provider == "demo":
        item["synthetic"] = True
    if widened:
        item["metric_aliases"] = metric_aliases(row.order.provider, row.order.data_type)
    if row.order.provider in ("apple", "garmin"):
        item.update(first_source_day=row.first_source_day, last_source_day=row.last_source_day)
    return item


def _entry(row: ArchiveRecord, signer: ArchiveEvidence | None) -> dict:
    provider = row.order.provider
    namespace = provider if provider in ("garmin", "apple") else "google"
    reference = (
        _local_reference(row, signer)
        if provider in ("manual", "demo", "plugin")
        else raw_reference(namespace, row.order.id, row.payload_hash)
    )
    if reference is None:
        raise ArchiveRefusal("archive_record_unavailable")
    item = {
        "provider": row.order.provider,
        "data_type": row.order.data_type,
        "start": instant_text(row.order.start),
        "end": instant_text(row.end),
        "source_timezone": row.source_timezone,
        "payload": None,
        "evidence_id": reference,
        "representation": "raw",
    }
    if provider in ("manual", "demo", "plugin"):
        item.update(_local_fields(row))
    if provider in ("garmin", "apple"):
        item.update(
            source_day=row.order.source_day.isoformat() if row.order.source_day else None,
            projection_quarantined=row.projection_quarantined,
        )
    if provider == "apple":
        if row.apple_channel not in ("export", "hae"):
            raise ArchiveRefusal("archive_record_unavailable")
        item.update(apple_channel=row.apple_channel, apple_kind=row.apple_kind)
    return item


def _safe_zone(value: str | None) -> str | None:
    try:
        return iana_zone(value).key if value is not None else None
    except ValueError:
        return None


def _protected_reference(row: ArchiveRecord, signer: ArchiveEvidence | None) -> str:
    if signer is None:
        raise ArchiveRefusal("archive_record_unavailable")
    try:
        store = "raw" if row.order.provider == "fit" else row.order.plugin_store or "direct"
        return signer.version(row.order.provider, store, row.order.id, row.payload_hash)
    except (TypeError, ValueError):
        raise ArchiveRefusal("archive_record_unavailable") from None


def _local_reference(row: ArchiveRecord, signer: ArchiveEvidence | None) -> str | None:
    identifier = row.order.id
    match row.order.provider:
        case "manual":
            return f"record.manual.{identifier}.{row.payload_hash}"
        case "demo":
            return f"projection.demo.{row.order.data_type}.{identifier}.{row.payload_hash}"
        case "plugin":
            return _protected_reference(row, signer)
    return None


def _local_fields(row: ArchiveRecord) -> dict:
    match row.order.provider:
        case "demo":
            return dict(
                synthetic=True,
                source_timezone=_safe_zone(row.source_timezone),
                representation="sample_projection",
            )
        case "manual":
            return {"representation": "manual_entry"}
        case "plugin":
            return dict(
                plugin_id=row.plugin_id,
                plugin_channel=row.plugin_channel,
                payload_policy="plugin_health_fields_only",
                representation="plugin_health_fields",
                source_timezone=_safe_zone(row.source_timezone),
            )
    return {}


def _inline(row: ArchiveRecord, entry: dict, body: bytes) -> dict:
    payload = json.loads(body)
    order = row.order
    if order.provider == "plugin" and payload is None:
        return entry | {"representation": "plugin_metadata"}
    if order.provider == "manual" and order.start is not None and isinstance(order.id, UUID):
        entry["evidence_id"] = manual_witness(
            order.id, order.data_type, entry["start"], entry["end"], payload
        )
    if order.provider == "demo" and order.start is not None and isinstance(order.id, UUID):
        end = as_utc(row.end)
        times = (order.start,) if end is None else (order.start, end)
        entry["evidence_id"] = sample_witness(order.id, order.data_type, payload, times)
    return entry | {"payload": payload}


async def _list_page(session: AsyncSession, read: _PageRead, page: dict) -> dict:
    rows = await candidates(session, read.plan, read.position)
    orders = [row.order for row in rows if isinstance(row, ArchiveRecord)]
    read = replace(read, labels=await device_labels(session, read.signer, orders))
    ordinal = (
        read.position.ordinal
        if isinstance(read.position, (InventoryPosition, RecordsPosition))
        else read.plan.query.offset
    )
    field = "streams" if read.plan.query.action == "inventory" else "records"
    initial = page
    for index, row in enumerate(rows[: read.plan.query.limit], start=1):
        more = index < len(rows)
        continuation = read.list_cursor(row, ordinal + index, page) if more else {}
        fresh = initial | continuation
        if isinstance(row, ArchiveStream):
            item = _stream(row, read.plan.widened)
        else:
            entry = _entry(row, read.signer)
            fresh[field] = [entry]
            room = PAGE_BYTES - (_size(fresh) - len("null"))
            item = await _record(session, read, row, entry, room)
        fresh[field] = [item]
        if _size(fresh) > PAGE_BYTES:
            raise ArchiveRefusal("response_budget_exceeded")
        items = [*page[field], item]
        tentative = fresh | {field: items}
        if _size(tentative) > PAGE_BYTES:
            break
        page = tentative
    return _checked_page(page)


async def _fit_file(
    session: AsyncSession, read: _PageRead, row: ArchiveRecord, admitted: Select
) -> dict:
    raw = await database(session).archive_fit_metadata(session, admitted, FIT_FILE.json_key)
    if raw is None:
        raise ArchiveRefusal(read.changed)
    try:
        name, digest, parser = map(fit_scalar_value, raw)
    except InvalidArchiveJSON:
        raise ArchiveRefusal("archive_record_unavailable") from None
    if (
        not isinstance(digest, str)
        or not fullmatch(r"[0-9a-f]{64}", digest)
        or name != f"garmin-fit:file:{digest}"
        or type(parser) is not int
    ):
        raise ArchiveRefusal("archive_record_unavailable")
    # Keyed identity: neither the content digest nor an unkeyed hash of the file leaves.
    if read.signer is None or not isinstance(row.order.id, UUID):
        raise ArchiveRefusal("archive_record_unavailable")
    return {
        "file_id": read.signer.version("fit", "file", row.order.id, digest),
        "parser_version": parser,
    }


async def _project(
    session: AsyncSession, read: _PageRead, admitted: Select, offset: int, length: int
) -> ArchiveBytes:
    try:
        projection = await database(session).archive_canonical_bytes(
            session, admitted, offset, length
        )
    except InvalidArchiveJSON:
        raise ArchiveRefusal("archive_record_unavailable") from None
    if projection is None:
        raise ArchiveRefusal(read.changed)
    return projection


def _workout(row: ArchiveRecord) -> bool:
    """A FIT workout can select a track, so its witness is keyed even when its body names no
    device: a plain version digest would select it under any key, past ones included."""
    return row.order.provider == "fit" and row.order.data_type == FIT_EXERCISE.name


def _protected(row: ArchiveRecord, projection: ArchiveBytes) -> bool:
    return row.order.provider == "plugin" or bool(projection.payload_policy) or _workout(row)


def _byte_payload(read: _PageRead, position: BytesPosition, reference: str, next_byte: int) -> dict:
    continuation = (
        read.cipher.seal(position.model_copy(update={"byte_offset": next_byte}))
        if next_byte < position.total_bytes
        else None
    )
    return {
        "record_id": reference,
        "content_sha256": position.content_sha256,
        "total_bytes": position.total_bytes,
        "byte_offset": position.byte_offset,
        "chunk_cursor": continuation,
    }


async def _record(
    session: AsyncSession, read: _PageRead, row: ArchiveRecord, entry: dict, room: int
) -> dict:
    admitted = device_admission(
        session,
        row.order,
        read.plan.admitted(session, row.order, row.payload_hash, legacy_table=row.legacy_table),
        read.labels,
    )
    if row.order.provider == "fit" and row.order.data_type == FIT_FILE.name:
        return entry | {
            "evidence_id": _protected_reference(row, read.signer),
            "representation": "fit_file",
            "payload": await _fit_file(session, read, row, admitted),
        }
    projection = await _project(session, read, admitted, 0, max(0, room))
    if projection.payload_policy:
        initial_size = _size(entry)
        entry = entry | {
            "evidence_id": _protected_reference(row, read.signer),
            "representation": "filtered_json",
            "payload_policy": projection.payload_policy,
        }
        room -= _size(entry) - initial_size
    elif _workout(row):
        entry = entry | {"evidence_id": _protected_reference(row, read.signer)}
    if projection.wire_total <= room:
        try:
            return _inline(row, entry, projection.piece)
        except (ValueError, RecursionError):
            raise ArchiveRefusal("archive_record_unavailable") from None
    if row.order.provider in ("manual", "demo"):
        raise ArchiveRefusal("response_budget_exceeded")
    position = BytesPosition(
        query=read.fingerprint,
        revision=read.revision,
        target=row.order,
        payload_hash=row.payload_hash,
        content_sha256=projection.sha256,
        total_bytes=projection.total,
        byte_offset=0,
        witness=PROTECTED_WITNESS if _protected(row, projection) else None,
    )
    return entry | {
        "representation": "json_descriptor",
        "payload": _byte_payload(read, position, entry["evidence_id"], 0),
    }


async def _chunk(session: AsyncSession, read: _PageRead, position: BytesPosition) -> dict:
    if position.target.provider == "fit" and position.target.data_type == FIT_FILE.name:
        raise ArchiveRefusal("invalid_cursor")
    row = await target_row(session, read.plan, position.target)
    if row.payload_hash != position.payload_hash:
        raise ArchiveRefusal("invalid_cursor")
    labels = await device_labels(session, read.signer, [position.target])
    admitted = device_admission(
        session,
        position.target,
        read.plan.admitted(
            session, position.target, position.payload_hash, legacy_table=row.legacy_table
        ),
        labels,
    )
    offset = position.byte_offset
    projection = await _project(session, read, admitted, offset, CHUNK_BYTES)
    if (
        (row.order.provider == "plugin" and projection.total == 4 and projection.piece == b"null")
        or projection.total != position.total_bytes
        or projection.sha256 != position.content_sha256
        or len(projection.piece) != min(CHUNK_BYTES, position.total_bytes - offset)
    ):
        raise ArchiveRefusal("invalid_cursor")
    if (position.witness == PROTECTED_WITNESS) != _protected(row, projection):
        # A position from before keyed witnesses would resume under a different record ID:
        # the consumer fetches a fresh descriptor instead.
        raise ArchiveRefusal("stale_cursor")
    entry = _entry(row, read.signer)
    if projection.payload_policy:
        entry["payload_policy"] = projection.payload_policy
        entry["evidence_id"] = _protected_reference(row, read.signer)
    elif _workout(row):
        entry["evidence_id"] = _protected_reference(row, read.signer)
    payload = _byte_payload(read, position, entry["evidence_id"], offset + len(projection.piece))
    payload["chunk_base64"] = base64.b64encode(projection.piece).decode("ascii")
    return entry | {"representation": "json_chunk", "payload": payload}
