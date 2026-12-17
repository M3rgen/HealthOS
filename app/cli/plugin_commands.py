"""The fixed host CLI group. Discovering commands never loads installed plugin code."""

from __future__ import annotations

import asyncio
import json
import re
import signal
import sys
import threading
import webbrowser
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, cast

import typer

from app.core.plugin_dispatch_port import import_receipt_observer, is_worker_dispatch
from app.core.plugin_metric_contract import MetricHistoryError
from app.core.plugin_paths import LOCAL_ID, PLUGIN_ID
from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_types import ImportProgress, ImportSummary, OperationId
from app.services.operations import plugin_operator_reads
from app.services.operations.metric_history_store import MetricHistoryStore
from app.services.operations.plugin_operator_actions import OutcomeNotUnknown, reopen_outcome
from app.services.operations.plugin_process_watch import (
    OutcomeUnknown,
    WorkerCapacity,
    WorkerUnavailable,
)
from app.services.operations.plugin_settings import PluginSettingsError
from app.services.providers.plugin_ingress import IngressError
from app.services.synchronization.plugin_runtime import WorkerAdmissionError

from . import plugin_authoring
from .plugin_development import DevelopmentHost, PluginCommandError, serve_request
from .plugin_metric_history import HistoryRequest, MetricHistoryCommand, emit_history
from .plugin_operator import CoreRecovery, PluginOperator, utc_day


@dataclass(frozen=True)
class PluginCommands:
    operator: Callable[[], PluginOperator | AbstractAsyncContextManager[PluginOperator]]
    recovery: Callable[[], CoreRecovery | AbstractAsyncContextManager[CoreRecovery]]
    development: Callable[[], DevelopmentHost]
    active_operator: Callable[[str], AbstractAsyncContextManager[PluginOperator]] | None = None
    history: Callable[[], AbstractAsyncContextManager[MetricHistoryStore]] | None = None
    status_reader: Callable[[str], Awaitable[Mapping[str, object]]] | None = None
    umay_catalog: Callable[[], Awaitable[tuple[bytes, str]]] | None = None

    def for_plugin(
        self, owner: str
    ) -> PluginOperator | AbstractAsyncContextManager[PluginOperator]:
        return self.active_operator(owner) if self.active_operator is not None else self.operator()


def operate[S, T](
    service: S | AbstractAsyncContextManager[S],
    operation: Callable[[S], Awaitable[T]],
) -> T:
    async def invoke() -> T:
        if isinstance(service, AbstractAsyncContextManager):
            async with service as scoped:
                return await operation(scoped)
        return await operation(service)

    async def with_signals() -> T:
        task = asyncio.current_task()
        if task is None or threading.current_thread() is not threading.main_thread():
            return await invoke()
        loop = asyncio.get_running_loop()
        previous = signal.getsignal(signal.SIGTERM)
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            return await invoke()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, previous)

    return asyncio.run(with_signals())


def dependencies(ctx: typer.Context) -> PluginCommands:
    host = ctx.find_object(PluginCommands)
    if host is None:
        raise PluginCommandError("plugin_runtime_unavailable", 1)
    return host


def safe_name(value: str, pattern: re.Pattern[str], code: str) -> str:
    if pattern.fullmatch(value) is None:
        raise PluginCommandError(code)
    return value


def plugin_id(value: str) -> str:
    return safe_name(value, PLUGIN_ID, "invalid_plugin_id")


@contextmanager
def diagnostic() -> Iterator[None]:
    try:
        yield
    except PluginCommandError as error:
        code, status = str(error), error.exit_code
    except MetricHistoryError as error:
        code, status = error.code, 2 if error.code in {"invalid_window", "invalid_cursor"} else 1
    except plugin_authoring.AuthoringError as error:
        code, status = str(error), 2
    except PluginSettingsError as error:
        known = {
            "secret_already_set",
            "secret_not_set",
            "secret_source_mismatch",
            "secret_source_missing",
            "rotate_at_source",
            "undeclared_secret",
            "invalid_secret_name",
            "secret_unavailable",
        }
        code = str(error) if str(error) in known else "plugin_configuration_unavailable"
        status = 2 if code in known - {"secret_unavailable"} else 1
    except IngressError as error:
        argument_errors = {"invalid_file", "invalid_filename", "unsupported_media"}
        unavailable = {"handler_unavailable", "archive_capacity", "import_busy", "import_stalled"}
        code = str(error) if str(error) in argument_errors | unavailable else "import_failed"
        status = 2 if code in argument_errors else 1
    except plugin_operator_reads.InvalidOutcomeReceipt:
        code, status = "invalid_outcome_receipt", 2
    except plugin_operator_reads.InvalidImportReceipt:
        code, status = "invalid_import_receipt", 1
    except OutcomeNotUnknown:
        code, status = "outcome_not_unknown", 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        code, status = "plugin_command_interrupted", 1
    except Exception:
        code, status = "plugin_command_failed", 1
    else:
        return
    typer.echo(code, err=True)
    raise typer.Exit(status)


def output(value: object) -> None:
    typer.echo(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )


def progress(event: ImportProgress) -> None:
    if event.stage in ("transfer", "processing") and type(event.completed) is int:
        typer.echo(
            f"{event.stage} {event.completed}"
            + (f"/{event.total}" if type(event.total) is int else ""),
            err=True,
        )


plugin_app = typer.Typer(help="Manage and develop HealthOS plugins.", no_args_is_help=True)


@plugin_app.command("new")
def new(
    plugin: str, destination: Path, repository: Annotated[str | None, typer.Option()] = None
) -> None:
    with diagnostic():
        plugin_authoring.new_project(plugin_id(plugin), destination, repository=repository)
        output({"status": "created"})


@plugin_app.command("check")
def check(
    path: Annotated[Path | None, typer.Argument()] = None,
    runtime_packages: Annotated[bool, typer.Option("--runtime-packages")] = False,
) -> None:
    with diagnostic():
        if runtime_packages == (path is not None):
            raise PluginCommandError("select_project_or_runtime_packages")
        if runtime_packages:
            output(plugin_authoring.runtime_packages())
        elif path is not None:
            if path.suffix.lower() == ".json" and not path.is_dir():
                plugin_authoring.check_index(path)
            else:
                plugin_authoring.check_project(path)
            output({"status": "checked"})


@plugin_app.command("share")
def share(path: Path, tag: Annotated[str, typer.Option("--tag")]) -> None:
    with diagnostic():
        url = plugin_authoring.share_project(path, tag=tag)
        if sys.stdout.isatty():
            try:
                if webbrowser.open_new_tab(url):
                    typer.echo(
                        "Review the public fields and submit the issue in your browser.", err=True
                    )
                    return
            except (OSError, webbrowser.Error):
                pass
        typer.echo("Open the link, review the public fields and submit the GitHub issue.", err=True)
        typer.echo(url)


def launch(ctx: typer.Context, project: Path | None, host: str, port: int) -> None:
    environment = dependencies(ctx).development()
    request = serve_request(host, port, environment, project)
    if request.development_directory is not None:
        plugin_authoring.check_project(request.development_directory)
        typer.echo(
            "Geliştirme eklentisi / Development plugin. "
            "This local plugin runs with full HealthOS process access.",
            err=True,
        )
    if environment.supervise(request) != 0:
        raise PluginCommandError("supervisor_failed", 1)


@plugin_app.command("serve")
def serve(ctx: typer.Context, host: str = "127.0.0.1", port: int = 8000) -> None:
    with diagnostic():
        launch(ctx, None, host, port)


@plugin_app.command("dev")
def dev(ctx: typer.Context, path: Path, host: str = "127.0.0.1", port: int = 8000) -> None:
    with diagnostic():
        launch(ctx, path, host, port)


@plugin_app.command("safe-mode")
def safe_mode(
    ctx: typer.Context, enabled: Annotated[bool, typer.Option("--on/--off")] = True
) -> None:
    with diagnostic():
        dependencies(ctx).development().mark_safe_boot(enabled)
        output({"next_boot_safe": enabled})


@plugin_app.command("token")
def token(
    ctx: typer.Context,
    plugin: str,
    secret: str,
    rotate: bool = False,
    file: Annotated[
        Path | None,
        typer.Option(
            "--file", help="Explicit source file; use --rotate --file at its writable source."
        ),
    ] = None,
) -> None:
    with diagnostic():
        owner = plugin_id(plugin)
        safe_name(secret, re.compile(r"[a-z][a-z0-9_]{0,47}"), "invalid_secret_name")
        if file is not None:
            if not file.is_file():
                raise PluginCommandError("file_not_found")
            file = file.absolute()
        host = dependencies(ctx)
        value = operate(
            host.operator(),
            lambda service: service.token(owner, secret, rotate=rotate, path=file),
        )
        if value is not None:
            typer.echo(value)
        else:
            output({"status": "bound"})


@plugin_app.command("import")
def import_file(ctx: typer.Context, plugin: str, handler: str, path: Path) -> None:
    with diagnostic():
        owner = plugin_id(plugin)
        safe_name(handler, LOCAL_ID, "invalid_handler")
        if not path.is_file():
            raise PluginCommandError("file_not_found")
        output(
            operate(
                dependencies(ctx).for_plugin(owner),
                lambda op: import_with_diagnostics(op, owner, handler, path),
            )
        )


async def import_with_diagnostics(
    op: PluginOperator, owner: str, handler: str, path: Path
) -> ImportSummary:
    published = op.imports.host.registry.snapshot().get(owner)
    if published is None or not is_worker_dispatch(published.dispatch):
        return await op.import_file(owner, handler, path, progress)

    operation_id: OperationId | None = None

    def remember(receipt: OperationId) -> None:
        nonlocal operation_id
        operation_id = receipt

    def report(event: ImportProgress) -> None:
        remember(event.operation_id)
        progress(event)

    token = import_receipt_observer.set(remember)
    try:
        return await op.import_file(owner, handler, path, report)
    except IngressError as error:
        code = str(error)
        if error.status_code != 503 or code not in plugin_operator_reads.WORKER_IMPORT_ERRORS:
            raise
        if operation_id is not None and plugin_operator_reads.valid_outcome_id(
            "import", operation_id
        ):
            code += f" operation_id={operation_id}"
        raise PluginCommandError(code, 1) from None
    finally:
        import_receipt_observer.reset(token)


@plugin_app.command("status")
def status(ctx: typer.Context, plugin: str) -> None:
    with diagnostic():
        owner = plugin_id(plugin)
        host = dependencies(ctx)
        if host.status_reader is not None:
            output(operate(owner, host.status_reader))
        else:
            output(operate(host.operator(), lambda op: op.status(owner)))


@plugin_app.command("replay")
def replay(ctx: typer.Context, plugin: str, since: Annotated[str, typer.Option("--since")]) -> None:
    with diagnostic():
        owner, day = plugin_id(plugin), utc_day(since)
        try:
            output(operate(dependencies(ctx).for_plugin(owner), lambda op: op.replay(owner, day)))
        except OutcomeUnknown:
            raise PluginCommandError("outcome_unknown", 1) from None
        except (WorkerCapacity, WorkerUnavailable, WorkerAdmissionError, CheckoutUnavailable):
            raise PluginCommandError("replay_unavailable", 1) from None


@plugin_app.command("metric-history", cls=MetricHistoryCommand)
def metric_history(
    ctx: typer.Context,
    plugin: str,
    metric: str,
    owner: Annotated[str | None, typer.Option("--owner")] = None,
    limit: Annotated[str, typer.Option("--limit", metavar="1–64")] = "20",
    format: Annotated[str, typer.Option("--format", metavar="json|ndjson")] = "json",
) -> None:
    """Saklanan eklenti metriklerini oku."""
    with diagnostic():
        service = dependencies(ctx).history
        if service is None:
            raise PluginCommandError("plugin_runtime_unavailable", 1)
        target = (plugin_id(plugin), safe_name(metric, LOCAL_ID, "invalid_metric_id"))
        request = HistoryRequest.from_context(ctx, target, owner, limit, output_format=format)
        operate(service(), lambda store: emit_history(store, request, typer.echo))


@plugin_app.command("umay-catalog")
def umay_catalog(ctx: typer.Context) -> None:
    """Print the active plugins' Umay tool catalog; its SHA-256 goes to stderr.

    Etkin eklentilerin Umay araç kataloğunu yazar; SHA-256 özeti standart hataya gider.
    """
    with diagnostic():
        reader = dependencies(ctx).umay_catalog
        if reader is None:
            raise PluginCommandError("plugin_runtime_unavailable", 1)
        encoded, digest = operate(reader, lambda read: read())
        # The exact bytes the bridge pins: redirect stdout to the catalog file unchanged.
        typer.echo(encoded, nl=False)
        typer.echo(f"sha256={digest}", err=True)


def repair(ctx: typer.Context, plugin: str, action: Literal["disable", "remove"]) -> None:
    with diagnostic():
        owner = plugin_id(plugin)
        output(operate(dependencies(ctx).recovery(), lambda service: service.apply(owner, action)))


@plugin_app.command("disable")
def disable(ctx: typer.Context, plugin: str) -> None:
    repair(ctx, plugin, "disable")


@plugin_app.command("remove")
def remove(ctx: typer.Context, plugin: str) -> None:
    repair(ctx, plugin, "remove")


@plugin_app.command("outcome-unknown")
def outcome_unknown(ctx: typer.Context, plugin: str) -> None:
    """Sonucu belirsiz eklenti kayıtlarını listele."""
    with diagnostic():
        owner = plugin_id(plugin)
        output(
            operate(
                dependencies(ctx).operator(),
                lambda op: plugin_operator_reads.uncertain_outcomes(op.sessions, owner),
            )
        )


@plugin_app.command("reopen-outcome")
def reopen(
    ctx: typer.Context,
    plugin: str,
    kind: str,
    receipt_id: str,
    scope: Annotated[
        str | None, typer.Option(help="Webhook işleyicisi veya olay aboneliği.")
    ] = None,
) -> None:
    """Sonucu belirsiz tek kaydı yeniden işlemeye aç."""
    with diagnostic():
        target = plugin_operator_reads.OutcomeTarget(
            plugin_id(plugin), cast(plugin_operator_reads.OutcomeKind, kind), receipt_id, scope
        )
        operate(dependencies(ctx).operator(), lambda op: reopen_outcome(op.sessions, target))
        output({"status": "reopened"})
        typer.echo("Yeniden işleme aynı yan etkiyi yineleyebilir.", err=True)
