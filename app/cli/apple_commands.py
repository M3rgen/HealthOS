"""Apple Health export import, status, receiver recovery and archive replay."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Coroutine
from contextlib import aclosing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import anyio
import typer
from sqlalchemy.exc import SQLAlchemyError

from app.cli._context import context
from app.core.apple_receiver_token import write_receiver_token
from app.core.config import Settings
from app.db.contracts import OwnershipLost
from app.services.providers import apple_import as service
from app.services.providers import apple_import_status, apple_receiver

PATH_ARGUMENT = typer.Argument(..., help="export.zip veya export.xml.")
TOKEN_FILE_OPTION = typer.Option(None, "--file", help="Belirtecin yazılacağı dosya.")


def apple_token(
    rotate: bool = typer.Option(False, "--rotate", help="Var olan belirteci yenisiyle değiştir."),
    file: Path | None = TOKEN_FILE_OPTION,
) -> None:
    """Health Auto Export belirtecini yalnızca özel bir dosyaya yaz."""
    target = file or context.settings().apple_receiver_token_file
    if target is None:
        typer.echo("--file veya APPLE_RECEIVER_TOKEN_FILE ile bir dosya seç.", err=True)
        raise typer.Exit(2)
    try:
        write_receiver_token(target.expanduser(), rotate=rotate)
    except FileExistsError:
        typer.echo("Belirteç dosyası zaten var. Yenilemek için --rotate kullan.", err=True)
        raise typer.Exit(1) from None
    except (OSError, RuntimeError):
        typer.echo("Apple Sağlık belirteci dosyaya yazılamadı.", err=True)
        raise typer.Exit(1) from None
    typer.echo("Apple Sağlık belirteci dosyaya yazıldı.")


def _settings() -> Settings:
    settings = context.settings()
    if not settings.apple_enabled:
        typer.echo("Apple Sağlık kaynağı bu kurulumda kapalı.", err=True)
        raise typer.Exit(2)
    return settings


def _show(command: Coroutine[Any, Any, Any]) -> None:
    try:
        report = context.run(command)
    except service.AppleImportError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except (SQLAlchemyError, OwnershipLost):
        typer.echo(apple_import_status.IMPORT_ERRORS["archive_unavailable"], err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))


async def _chunks(path: Path) -> AsyncGenerator[bytes]:
    try:
        async with await anyio.open_file(path, "rb") as handle:
            while chunk := await handle.read(1024**2):
                yield chunk
    except OSError as exc:
        raise service.ImportInterrupted("Apple Sağlık dosyası okunamadı.") from exc


def apple_import(path: Path = PATH_ARGUMENT) -> None:
    """Sağlık uygulamasının dışa aktarmasını (export.zip/export.xml) arşive al."""
    settings = _settings()
    if not path.is_file():
        typer.echo("Apple Sağlık dosyası bulunamadı.", err=True)
        raise typer.Exit(2)
    sessions = context.sessions

    async def command():
        async with aclosing(_chunks(path)) as chunks:
            return await service.import_stream(
                sessions,
                chunks,
                origin=apple_import_status.CLI,
                filename=path.name,
                max_bytes=settings.apple_import_max_upload_bytes,
                max_uncompressed=settings.apple_import_max_uncompressed,
            )

    _show(command())


def apple_status() -> None:
    """Apple Sağlık içe aktarma ve telefon alıcısı durumunu göster."""
    _settings()
    sessions = context.sessions

    async def command():
        async with sessions() as session:
            return await apple_import_status.import_status(session)

    _show(command())


def apple_replay_pending() -> None:
    """Apple Sağlık alıcısının bekleyen gövdelerini işle."""
    _settings()
    _show(apple_receiver.replay_pending(context.sessions))


def apple_normalize(
    since: str | None = typer.Option(None, "--since", help="İlk gün, YYYY-AA-GG."),
) -> None:
    """Arşivdeki Apple Sağlık kayıtlarını yeniden işle."""
    _settings()
    try:
        start = date.fromisoformat(since) if since else None
    except ValueError:
        typer.echo("Tarih biçimi YYYY-AA-GG olmalı.", err=True)
        raise typer.Exit(2) from None
    sessions = context.sessions

    async def command():
        cutoff = datetime.combine(start, datetime.min.time(), UTC) if start else None
        stats = await service.normalize_existing(sessions, cutoff)
        return stats.as_dict()

    _show(command())
