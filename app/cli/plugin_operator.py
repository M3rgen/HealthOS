"""Host-owned operational adapters. A recovery command never requests an active callback."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_dispatch_port import Dispatch, ReplayUnit, dispatch_for, is_worker_dispatch
from app.core.plugin_sdk import ArchiveBatch, CallContext
from app.core.plugin_sdk_protocol import CheckoutUnavailable, SdkError
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ArchivedRecord,
    ImportProgress,
    ImportSummary,
    Manifest,
)
from app.db.dialect import PluginPortCommits, first_plugin_checkout
from app.db.plugin_commit import COMMIT_ERRORS, commit_ack_lost
from app.services.operations import plugin_operator_reads
from app.services.operations.plugin_lifecycle import PluginLifecycle
from app.services.operations.plugin_process_watch import OutcomeUnknown
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.operations.plugin_state import ActivationRequest
from app.services.operations.plugin_transaction_handles import connection_credits
from app.services.providers.plugin_imports import PluginImports
from app.services.synchronization.plugin_runtime import current_admission

from .plugin_development import PluginCommandError


@dataclass(frozen=True)
class ReceiverStatus:
    handler_enabled: bool = False
    public_grant: bool = False
    ingress_verified: bool = False
    token_present: bool = False


@dataclass(frozen=True)
class ReplayBinding:
    call: CallContext
    normalizers: Mapping[
        str, Callable[[CallContext, ArchiveBatch, Sequence[ArchivedRecord]], Awaitable[int]]
    ]

    # A standalone operator can supply a local replay scope without a plugin runtime.
    @property
    def dispatch(self) -> None:
        return None


type ReplayScope = Callable[[str], AbstractAsyncContextManager[ReplayBinding]]


def utc_day(raw: str) -> date:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            raise ValueError
        return date.fromisoformat(raw)
    except ValueError:
        raise PluginCommandError("invalid_utc_date") from None


@dataclass(frozen=True)
class PluginOperator:
    sessions: async_sessionmaker[AsyncSession]
    configuration: PluginConfiguration
    imports: PluginImports
    receiver_status: Callable[[str], Awaitable[ReceiverStatus]]
    replay_scope: ReplayScope

    async def manifest(self, plugin_id: str) -> Manifest:
        manifest = await plugin_operator_reads.release_manifest(self.sessions, plugin_id)
        if manifest is None:
            raise PluginCommandError("plugin_not_installed")
        return manifest

    async def token(
        self, plugin_id: str, secret: str, *, rotate: bool, path: Path | None
    ) -> str | None:
        manifest = await self.manifest(plugin_id)
        if path is None:
            return await self.configuration.generate_secret(
                plugin_id, manifest, secret, actor_category="operator", rotate=rotate
            )
        if rotate:
            return await self.configuration.rotate_adopted_secret(plugin_id, manifest, secret, path)
        await self.configuration.adopt_secret(
            plugin_id, manifest, secret, path, actor_category="operator"
        )
        return None

    async def import_file(
        self, plugin_id: str, handler: str, path: Path, progress: Callable[[ImportProgress], None]
    ) -> ImportSummary:
        return await self.imports.file(plugin_id, handler, path, progress=progress)

    async def status(self, plugin_id: str) -> dict:
        flags = await self.receiver_status(plugin_id)
        try:
            retained = await plugin_operator_reads.operator_history(self.sessions, plugin_id)
        except plugin_operator_reads.InvalidImportReceipt:
            raise PluginCommandError("invalid_import_receipt", 1) from None
        return {
            "installed": retained.installed,
            "active": retained.active and plugin_id in self.imports.host.registry.snapshot(),
            "handler_enabled": flags.handler_enabled,
            "public_grant": flags.public_grant,
            "ingress_verified": flags.ingress_verified,
            "token_present": flags.token_present,
            "imports": retained.imports,
        }

    async def replay(self, plugin_id: str, since: date) -> dict[str, int]:
        async with self.replay_scope(plugin_id) as binding:
            if binding.call.plugin_id != plugin_id or not binding.normalizers:
                raise PluginCommandError("normalizer_unavailable", 1)
            admission = current_admission(plugin_id)
            deadline = (
                admission.deadline
                if admission is not None
                else asyncio.get_running_loop().time() + DEFAULT_BUDGETS.callback_seconds
            )
            dispatch = dispatch_for(admission.published if admission is not None else binding)
            if admission is None or not is_worker_dispatch(admission.published.dispatch):
                return await self._replay_pages(binding, dispatch, since, deadline)
            return await self._worker_replay(binding, dispatch, since, deadline)

    async def _worker_replay(
        self, binding: ReplayBinding, dispatch: Dispatch, since: date, deadline: float
    ) -> dict[str, int]:
        engine = self.sessions.kw.get("bind")
        commits = PluginPortCommits(engine)
        try:
            async with (
                connection_credits(self.sessions).take(deadline, passing=True) as checkout,
                first_plugin_checkout(engine, checkout),
            ):
                with commits.observe():
                    return await self._replay_pages(
                        binding, dispatch, since, deadline, check_worker_admission=True
                    )
        except COMMIT_ERRORS as error:
            if commits.pending and commit_ack_lost(error):
                raise OutcomeUnknown() from None
            raise
        except asyncio.CancelledError:
            if commits.pending or commits.confirmed:
                raise OutcomeUnknown() from None
            raise
        except SdkError as error:
            if error.args == ("transaction_busy",) and not isinstance(error, CheckoutUnavailable):
                raise PluginCommandError("replay_unavailable", 1) from None
            raise

    async def _replay_pages(
        self,
        binding: ReplayBinding,
        dispatch: Dispatch,
        since: date,
        deadline: float,
        *,
        check_worker_admission: bool = False,
    ) -> dict[str, int]:
        records = rows = 0
        call = binding.call
        async with call.db.transaction() as tx, call.archive.batch(transaction=tx) as batch:
            unit = ReplayUnit(batch, tx)
            for kind, proxy in binding.normalizers.items():
                pages = call.archive.replay(
                    kind, since=since.isoformat(), transaction=tx, page_size=5000
                )
                async with aclosing(pages) if isinstance(pages, AsyncGenerator) else nullcontext():
                    async for page in pages:
                        count = await dispatch.normalize(
                            proxy, call, page, unit=unit, deadline=deadline
                        )
                        if type(count) is not int or count < 0:
                            raise PluginCommandError("invalid_replay_result", 1)
                        records += len(page)
                        rows += count
            if check_worker_admission:
                current_admission(call.plugin_id)
        return {"records": records, "rows": rows}


@dataclass(frozen=True)
class CoreRecovery:
    lifecycle: PluginLifecycle

    async def apply(self, plugin_id: str, action: Literal["disable", "remove"]) -> dict:
        service = self.lifecycle
        if not service.safe_mode:
            raise PluginCommandError("safe_mode_required", 1)
        key = str(uuid4())
        evidence = hashlib.sha256((action + " " + plugin_id).encode()).hexdigest()
        admission = await service.state.admit(
            ActivationRequest(plugin_id, action, "local-cli", "operator", key, evidence),
            boot_generation=service.boot_generation,
            core_repair=True,
        )
        if admission.lease is None:
            raise PluginCommandError("activation_unavailable", 1)
        service.boot_generation = admission.lease.boot_generation
        result = await service.stage(admission.lease)
        if result.status == "failed":
            raise PluginCommandError("recovery_failed", 1)
        return {"operation_id": admission.lease.operation_id, "status": result.status}
