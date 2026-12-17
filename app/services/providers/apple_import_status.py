"""Value-free status for Apple file imports and receiver deliveries."""

from collections.abc import Mapping
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.apple.records import EXPORT, HAE, KINDS
from app.core.timeutil import as_utc
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord
from app.schemas.apple import (
    AppleImportRow,
    ApplePackage,
    AppleProgress,
    AppleReceiverRow,
    AppleStatus,
)
from app.schemas.status import AppleHealth
from app.services.providers import apple_archive, apple_packages

UPLOAD, CLI = "upload", "cli"
IMPORT_ERRORS = {
    "interrupted": "İçe aktarma yarıda kesildi. Dosyayı yeniden içe aktarabilirsin.",
    "format": "Apple Sağlık dışa aktarması okunamadı.",
    "limit": "Dışa aktarma dosya boyutu veya kayıt sayısı sınırını aşıyor.",
    "output": "Açılan dosya boyut sınırını aşıyor.",
    "ratio": "ZIP açıldığında sıkıştırma oranı sınırını aşıyor (zip bombası olabilir).",
    "archive_unavailable": "Arşive yazılamadı. Biraz sonra yeniden dene.",
}
DEFAULT_ERROR = "İçe aktarma tamamlanamadı."


def display_filename(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    base = value.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in base if char.isprintable()).strip()
    return name[:200] if name and name not in {".", ".."} else None


def _counters(value: object, names: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    return {name: item for name in names if type(item := value.get(name)) is int}


def _safe_summary(value: object) -> dict:
    # Pre-core imports can contain parser exception text, ZIP paths and arbitrary XML tags.
    if not isinstance(value, dict):
        return {}
    summary: dict = _counters(value, ("xml_bytes", "skipped"))
    if value.get("format") in ("zip", "xml"):
        summary["format"] = value["format"]
    if member := display_filename(value.get("member")):
        summary["member"] = member
    if counts := _counters(value.get("counts"), KINDS):
        summary["counts"] = counts
    if normalize := _counters(
        value.get("normalize"), ("inserted", "updated", "unchanged", "skipped")
    ):
        summary["normalize"] = normalize
    return summary


def import_row(item: AppleImport, package: ApplePackage | None = None) -> AppleImportRow:
    row = apple_archive.import_as_dict(item)
    row["filename"] = display_filename(item.filename)
    row["error"] = IMPORT_ERRORS.get(item.error, DEFAULT_ERROR) if item.error else None
    row["summary"] = _safe_summary(item.summary)
    row["package"] = package
    return cast(AppleImportRow, row)


def _progress(row: AppleImportRow) -> AppleProgress:
    return {
        "import_id": row["id"],
        "origin": row["origin"],
        "filename": row["filename"],
        "started_at": row["started_at"],
        "bytes_read": row["bytes_read"],
        "xml_bytes": row["summary"].get("xml_bytes", 0),
        "records_read": row["records_read"],
        "records_new": row["records_new"],
        "rows_written": row["rows_written"],
        "format": row["summary"].get("format"),
        "export_date": row["export_date"],
    }


async def _receiver_status(session: AsyncSession) -> list[AppleReceiverRow]:
    rows = await session.execute(
        select(AppleImport.status, AppleImport.finished_at, AppleImport.error, AppleImport.summary)
        .where(
            AppleImport.channel == HAE,
            AppleImport.origin == "receiver",
            AppleImport.status.in_((apple_archive.DONE, apple_archive.FAILED)),
        )
        .order_by(AppleImport.started_at.desc(), AppleImport.id.desc())
        .limit(10)
    )
    return [
        {
            "status": status,
            "finished_at": as_utc(finished_at).isoformat() if finished_at else None,
            "error": "format" if error == "format" else "unknown" if error else None,
            "summary": _counters(
                summary, ("accepted", "invalid", "skipped", "normalization_skipped")
            ),
        }
        for status, finished_at, error, summary in rows
    ]


async def import_status(session: AsyncSession) -> AppleStatus:
    rows = await session.scalars(
        select(AppleImport)
        .where(AppleImport.channel == EXPORT, AppleImport.origin.in_((UPLOAD, CLI)))
        .order_by(AppleImport.started_at.desc(), AppleImport.id.desc())
        .limit(10)
    )
    recent = rows.all()
    packages = await apple_packages.package_views(session, [row.id for row in recent])
    imports = [import_row(row, packages.get(row.id)) for row in recent]
    running = next(
        (_progress(row) for row in imports if row["status"] == apple_archive.RUNNING), None
    )
    pending = await session.scalar(
        apple_archive.pending_receiver_payloads().with_only_columns(func.count(ApplePayload.id))
    )
    return {
        "running": running,
        "imports": imports,
        "receiver": await _receiver_status(session),
        "pending_payloads": pending or 0,
    }


async def connection_status(session: AsyncSession) -> AppleHealth:
    """Latest successful file import and number of retained raw record versions."""
    latest = (
        select(func.max(AppleImport.finished_at))
        .where(
            AppleImport.channel == EXPORT,
            AppleImport.origin.in_((UPLOAD, CLI)),
            AppleImport.status == apple_archive.DONE,
        )
        .scalar_subquery()
    )
    count, last_import = (
        await session.execute(select(func.count(AppleRawRecord.id), latest))
    ).one()
    return {
        "enabled": True,
        "last_import_at": as_utc(last_import).isoformat() if last_import is not None else None,
        "raw_records": count,
    }
