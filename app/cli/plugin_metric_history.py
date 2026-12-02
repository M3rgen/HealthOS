"""Read retained publications without opening the plugin host."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

import typer
from typer._coercion import resolve_type_descriptor
from typer.core import TyperCommand, TyperOption

from app.core import plugin_metric_contract as contract
from app.core.plugin_evidence_codec import HEX64, encode_json
from app.core.plugin_health_contract import CivilWindow, HealthReadError
from app.core.plugin_types import DEFAULT_BUDGETS
from app.services.interpretation.metric_publication import (
    HistoryQuery,
    history_page,
    history_window_key,
)
from app.services.operations.metric_history_store import HistoryOwner, MetricHistoryStore

from .plugin_development import PluginCommandError

type OutputFormat = Literal["json", "ndjson"]
_FILTERS = "metric_history_filters"


def _collect_filter(ctx: typer.Context, param: TyperOption, value: str | None) -> None:
    if value is not None:
        ctx.meta.setdefault(_FILTERS, {})[param.name] = value


class MetricHistoryCommand(TyperCommand):
    """Collect the linked civil-window filters and cursor as one request."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        filters = (
            ("--first", "İlk gün (YYYY-MM-DD)."),
            ("--until", "Aralığın dışındaki ilk gün (YYYY-MM-DD)."),
            ("--timezone", "Pencerenin IANA saat dilimi."),
            ("--cursor", "Son teslim edilen kayıt kimliği."),
            ("--detail", "Geçmiş ayrıntısı (full veya summary)."),
        )
        self.params.extend(
            TyperOption(
                param_decls=[name],
                type_descriptor=resolve_type_descriptor(str, typer.Option()),
                help=description,
                default=None,
                expose_value=False,
                callback=_collect_filter,
            )
            for name, description in filters
        )


@dataclass(frozen=True, slots=True)
class HistoryRequest:
    plugin: str
    owner: str | None
    query: HistoryQuery
    format: OutputFormat

    @classmethod
    def from_context(
        cls,
        ctx: typer.Context,
        target: tuple[str, str],
        owner: str | None,
        limit: str,
        *,
        output_format: str,
    ) -> "HistoryRequest":
        plugin, metric = target
        if output_format not in ("json", "ndjson"):
            raise PluginCommandError("invalid_history_format")
        if (
            len(limit) > 2
            or not limit.isascii()
            or not limit.isdecimal()
            or not 1 <= int(limit) <= 64
        ):
            raise PluginCommandError("invalid_history_limit")
        filters = ctx.meta.get(_FILTERS, {})
        detail = filters.get("detail", "full")
        if detail not in ("full", "summary"):
            raise PluginCommandError("invalid_history_detail")
        first, until, timezone = (filters.get(name) for name in ("first", "until", "timezone"))
        window = None
        if any(value is not None for value in (first, until, timezone)):
            if first is None or until is None or timezone is None:
                raise PluginCommandError("invalid_window")
            window = CivilWindow(first, until, timezone)
        if owner is not None and not HEX64.fullmatch(owner):
            raise PluginCommandError("invalid_history_owner")
        try:
            cursor = filters.get("cursor")
            contract.parse_history_cursor(cursor)
            key = history_window_key(window, days=DEFAULT_BUDGETS.metric_days)
            query = HistoryQuery(metric, key, cursor, detail=detail, limit=int(limit))
        except HealthReadError:
            raise PluginCommandError("invalid_window") from None
        return cls(plugin, owner, query, output_format)


async def _owner(store: MetricHistoryStore, request: HistoryRequest) -> str | None:
    if request.owner is not None:
        return request.owner
    owners = await store.owners(request.plugin)
    if any(
        kind not in ("development", "installed") or not HEX64.fullmatch(key) for kind, key in owners
    ):
        raise PluginCommandError("invalid_history_owner", 1)
    if len(owners) > 1:
        for kind, key in owners:
            typer.echo(f"{kind} {key}", err=True)
        raise PluginCommandError("history_owner_required")
    return owners[0][1] if owners else None


async def emit_history(
    store: MetricHistoryStore, request: HistoryRequest, emit: Callable[[str], None]
) -> None:
    owner = await _owner(store, request)
    query = request.query
    if owner is None:
        if request.format == "json":
            emit(
                contract.encode_history(
                    contract.HistoryPage(1, (), None), detail=query.detail
                ).decode()
            )
        return
    scope = HistoryOwner(request.plugin, owner)
    while True:
        page = await history_page(store, scope, query)
        if request.format == "json":
            emit(contract.encode_history(page, detail=query.detail).decode())
            return
        for item in page.items:
            emit(encode_json(item).decode())
        if page.next_cursor is None:
            return
        query = replace(query, cursor=page.next_cursor)
