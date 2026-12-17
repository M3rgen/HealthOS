"""Local streaming export and offline verification commands."""

import asyncio
import io
import json
import os
import re
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Timer, current_thread, main_thread
from types import FrameType
from typing import Annotated, BinaryIO, cast

import typer
from pydantic import ValidationError

from app.cli._context import context
from app.cli.package_checks import daily_checks
from app.services.archive.package.export import ExportOptions, export_snapshot, plan_export
from app.services.archive.package.options import OMIT_GPS_HELP
from app.services.archive.package.privacy import CredentialMatch
from app.services.archive.package.rebuild_contract import RebuildContractError
from scripts import verify_package as verifier

WARNING = (
    "This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir."
)
PLAINTEXT = "The ZIP is unencrypted. / ZIP şifrelenmemiştir."


@contextmanager
def _stdout() -> Iterator[BinaryIO]:
    stream = typer.get_binary_stream("stdout")
    if (
        type(stream) is io.BufferedWriter
        and type(stream.raw) is io.FileIO
        and stream.raw.fileno() == 1
    ):
        # A buffered stdout may retry a failed write at interpreter exit and exit 120.
        stream.flush()
        with open(1, "wb", buffering=0, closefd=False) as sink:
            yield sink
    else:
        yield stream


async def _export(sink: BinaryIO, options: ExportOptions, *, plan: bool) -> None:
    checks = daily_checks(context.settings())
    async with context.sessions() as session:
        if plan:
            estimate = await plan_export(session, options, checks)
        else:
            await export_snapshot(session, sink, options, checks)
            return
    document = {
        **asdict(estimate),
        "options": {
            "derived": options.derived,
            "omit_gps_files_and_tracks": options.omit_gps_files_and_tracks,
        },
        "encrypted": False,
    }
    sink.write((json.dumps(document) + "\n").encode())
    sink.flush()


class _ExportTerminated(Exception):
    pass


class _InterruptibleOutput:
    def __init__(self, sink: BinaryIO) -> None:
        self.sink = sink
        self.terminated = False
        self.writing = False

    def write(self, data: bytes) -> int:
        self.writing = True
        try:
            # ZIP finalization may write while unwinding the snapshot.
            return len(data) if self.terminated else self.sink.write(data)
        finally:
            self.writing = False

    def flush(self) -> None:
        self.writing = True
        try:
            if not self.terminated:
                self.sink.flush()
        finally:
            self.writing = False


async def _export_until_term(
    sink: BinaryIO, options: ExportOptions, *, plan: bool, deadline: Timer | None = None
) -> None:
    if current_thread() is not main_thread():
        await _export(sink, options, plan=plan)
        return
    loop, task = asyncio.get_running_loop(), asyncio.current_task()
    output = _InterruptibleOutput(sink)

    def stop(_signum: int, _frame: FrameType | None) -> None:
        if output.terminated:
            return
        output.terminated = True
        if deadline is not None:
            deadline.start()
        if output.writing:
            # Interrupt a blocked pipe write, which cannot reach an await.
            raise _ExportTerminated
        if task is not None:
            loop.call_soon_threadsafe(task.cancel)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        await _export(cast(BinaryIO, output), options, plan=plan)
    except asyncio.CancelledError:
        if not output.terminated:
            raise
        raise _ExportTerminated from None
    finally:
        if deadline is None or not output.terminated:
            signal.signal(signal.SIGTERM, previous)
    if output.terminated:
        raise _ExportTerminated


def export_package(
    plan: Annotated[
        bool, typer.Option("--plan", help="Print a disk estimate as JSON / Disk tahminini JSON yaz")
    ] = False,
    no_derived: Annotated[
        bool,
        typer.Option("--no-derived", help="Omit derived snapshots / Türetilmiş kopyaları çıkar"),
    ] = False,
    no_location: Annotated[bool, typer.Option("--no-location", help=OMIT_GPS_HELP)] = False,
    run_token: Annotated[
        str | None,
        typer.Option("--run-token", help="Export run token / Dışa aktarım işlem belirteci"),
    ] = None,
) -> None:
    """Export the full archive as ZIP64 / Tüm arşivi ZIP64 olarak dışa aktar."""
    typer.echo(WARNING, err=True)
    typer.echo(PLAINTEXT, err=True)
    if run_token is not None and not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", run_token):
        typer.echo("Invalid export run token. / Dışa aktarım işlem belirteci geçersiz.", err=True)
        raise typer.Exit(2)
    typer.echo(
        f"--no-derived={int(no_derived)} --no-location={int(no_location)}",
        err=True,
    )
    options = ExportOptions(derived=not no_derived, omit_gps_files_and_tracks=no_location)
    try:
        with _stdout() as sink:
            if not plan and sink.isatty():
                typer.echo(
                    "Redirect ZIP output to a file or pipe. / "
                    "ZIP çıktısını dosyaya veya boruya yönlendirin.",
                    err=True,
                )
                raise typer.Exit(2)
            progress = (
                "Planning archive export / Arşiv dışa aktarımı planlanıyor"
                if plan
                else "Streaming archive export / Arşiv dışa aktarımı başladı"
            )
            typer.echo(progress, err=True)
            # Bound process exit even if driver or event-loop teardown stops making progress.
            previous = signal.getsignal(signal.SIGTERM)
            deadline = Timer(3, os.kill, args=(os.getpid(), signal.SIGKILL))
            deadline.daemon = True
            try:
                context.run(_export_until_term(sink, options, plan=plan, deadline=deadline))
            finally:
                deadline.cancel()
                if deadline.ident is not None:
                    deadline.join()
                    signal.signal(signal.SIGTERM, previous)
    except typer.Exit:
        raise
    except _ExportTerminated:
        typer.echo("Export interrupted. / Dışa aktarım kesildi.", err=True)
        raise typer.Exit(128 + signal.SIGTERM) from None
    except (CredentialMatch, RebuildContractError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except ValidationError as error:
        # A refused configuration names itself; any other setting error stays generic, since
        # pydantic's text can quote a value.
        typer.echo(_configuration_refusal(error), err=True)
        raise typer.Exit(1) from None
    except Exception:
        typer.echo("Archive export failed. / Arşiv dışa aktarımı başarısız oldu.", err=True)
        raise typer.Exit(1) from None


def _configuration_refusal(error: ValidationError) -> str:
    for item in error.errors():
        context_error = (item.get("ctx") or {}).get("error")
        if context_error is not None and "reserved for FIT file imports" in str(context_error):
            return str(context_error)
    return "Archive export failed. / Arşiv dışa aktarımı başarısız oldu."


def verify_package(
    file: Annotated[Path, typer.Argument(help="Package ZIP / Paket ZIP dosyası")],
    manifest_sha256: Annotated[
        str | None,
        typer.Option(
            "--manifest-sha256",
            metavar="HEX",
            help="Separately trusted manifest digest / Ayrı saklanan güvenilir bildirim özeti",
        ),
    ] = None,
) -> None:
    """Verify a package offline / Bir paketi çevrimdışı doğrula."""
    typer.echo(WARNING, err=True)
    typer.echo(PLAINTEXT, err=True)
    if manifest_sha256 is not None and not verifier.digest_text(manifest_sha256):
        typer.echo("Invalid manifest SHA-256. / Bildirim SHA-256 özeti geçersiz.", err=True)
        raise typer.Exit(2)
    try:
        result = verifier.verify_package(file, manifest_sha256)
        verifier.report(result)
    except verifier.VerificationError as error:
        typer.echo(f"{error.code} | {error}", err=True)
        raise typer.Exit(1) from None
    except OSError:
        typer.echo("Package verification failed. / Paket doğrulanamadı.", err=True)
        raise typer.Exit(1) from None
