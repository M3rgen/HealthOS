"""Core orchestration across the migration helper, process restart and plugin readiness."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.plugin_helper_protocol import HelperError, MigrationRequest, request_migration
from app.core.plugin_manifest import configuration_requirements
from app.core.plugin_types import (
    ActivationBusy,
    AppliedRevision,
    JsonValue,
    Manifest,
    PluginStateError,
)
from app.core.plugin_validation import PluginValidationError
from app.core.plugin_wire import CancelReason, WorkerCode
from app.db.plugin_commit import COMMIT_ERRORS
from app.db.role_check import database_role_risk
from app.models.plugins import InstalledPlugin, PluginVersion
from app.services.operations.plugin_catalog import await_worker
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin
from app.services.operations.plugin_process import SHUTDOWN_SECONDS
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.operations.plugin_state import (
    ActivationLease,
    ActivePointer,
    FailureCode,
    PluginStateStore,
)
from app.services.operations.plugin_worker_failures import (
    FailedStart,
    RunningWorker,
    WorkerFailures,
)
from app.services.operations.plugin_worker_loader import (
    ApprovedRelease,
    CandidateStopFailed,
    WorkerLoader,
    WorkerPlugin,
)
from app.services.operations.plugin_worker_ownership import worker_claim

type Status = Literal["active", "disabled", "removed", "pending_restart", "failed", "cancelled"]
type Builder = Callable[[RecordedPlugin, Mapping[str, JsonValue]], RegistrationBuilder]
type Migrate = Callable[[MigrationRequest], Awaitable[tuple[AppliedRevision, ...]]]
type Retire = Callable[[ActivationLease], Awaitable[None]]

logger = logging.getLogger(__name__)


class Drain(Protocol):
    def __call__(self, plugin_id: str, /, *, cancel: bool = True) -> Awaitable[None]: ...


@dataclass(frozen=True)
class LifecycleResult:
    plugin_id: str
    status: Status
    error_code: str | None = None


@dataclass(frozen=True)
class Phase:
    action: str
    stage: str
    restart_boot: int | None
    desired: RecordedPlugin | None
    privileged: bool


def local_migrations(socket: Path, helper_uid: int) -> Migrate:
    async def migrate(request: MigrationRequest) -> tuple[AppliedRevision, ...]:
        return await await_worker(
            asyncio.to_thread(request_migration, socket, request, helper_uid=helper_uid)
        )

    return migrate


async def activation_phase(
    state: PluginStateStore, lease: ActivationLease, *, safe_mode: bool
) -> Phase:
    async with state.fenced(lease) as (session, owned):
        evidence = owned.slot.candidate
        if evidence.get("configuration_pending"):
            raise PluginStateError("candidate_configuration_pending")
        desired = None
        privileged = False
        if not safe_mode:
            async with asyncio.timeout(5):
                privileged = await database_role_risk(session) is not None
        if not safe_mode and owned.operation.action not in {"disable", "remove"}:
            version = await session.get(
                PluginVersion, (lease.plugin_id, owned.plugin.desired_version)
            )
            if version is None or (version.archive_sha256, version.manifest_sha256) != (
                evidence.get("archive_digest"),
                evidence.get("manifest_digest"),
            ):
                raise PluginStateError("release_evidence_missing")
            desired = RecordedPlugin(
                lease.plugin_id,
                version.version,
                version.archive_sha256,
                version.manifest_sha256,
                cast(Manifest, version.manifest),
                lease.generation,
            )
        return Phase(
            owned.operation.action,
            owned.operation.stage,
            evidence.get("restart_boot_generation"),
            desired,
            privileged,
        )


class PluginLifecycle:
    """One instance per serving process. The boot generation is assigned by the supervisor."""

    def __init__(
        self,
        *,
        state: PluginStateStore,
        boot_generation: int,
        safe_mode: bool,
        loader: WorkerLoader,
        registry: PluginRegistry,
        configuration: PluginConfiguration,
        builder: Builder,
        migrate: Migrate,
        drain: Drain,
        retire_code: Retire,
    ) -> None:
        self.state, self.boot_generation, self.safe_mode = state, boot_generation, safe_mode
        self.loader, self.registry, self.configuration = loader, registry, configuration
        self.builder, self.migrate, self.drain, self.retire_code = (
            builder,
            migrate,
            drain,
            retire_code,
        )
        self._loaded: dict[str, RunningWorker] = {}
        self._candidate: asyncio.Task[LifecycleResult] | None = None
        self._candidate_worker: WorkerPlugin | None = None
        self._withdrawing: tuple[RunningWorker, asyncio.Task[tuple[bool, bool]]] | None = None
        self._deferred_boots: deque[str] = deque()
        self.failures = WorkerFailures(state, self._resume_boot)
        self.registrations_changed: Callable[[], Awaitable[None]] | None = None
        self._drain_failed: set[str] = set()
        self._lock = asyncio.Lock()
        self._booted = False
        self.closing = False

    @property
    def needs_reconciliation(self) -> bool:
        return bool(
            self._loaded
            or self._candidate
            or self._withdrawing
            or self._deferred_boots
            or self.failures.tasks
            or self.failures.pending
            or self.failures.recovered
            or self.failures.starting
        )

    async def active_plugin(self, plugin_id: str) -> WorkerPlugin | None:
        run = self._loaded.get(plugin_id)
        if self.safe_mode or self.closing or run is None or not run.worker.available:
            return None
        loaded = run.worker
        record = loaded.record
        # A separate CLI or supervisor may have advanced the durable state before
        # this process receives its restart. Only read the two matching primary keys.
        async with self.state.sessions() as session:
            current = await session.scalar(
                select(InstalledPlugin.id)
                .join(PluginVersion, PluginVersion.plugin_id == InstalledPlugin.id)
                .where(
                    InstalledPlugin.id == plugin_id,
                    InstalledPlugin.enabled.is_(True),
                    InstalledPlugin.operation_id == run.lease.operation_id,
                    InstalledPlugin.state == "active",
                    InstalledPlugin.generation == record.generation,
                    InstalledPlugin.current_version == record.version,
                    PluginVersion.version == record.version,
                    PluginVersion.archive_sha256 == record.archive_sha256,
                    PluginVersion.manifest_sha256 == record.manifest_sha256,
                )
            )
        if current is None or self.safe_mode or self._loaded.get(plugin_id) is not run:
            return None
        if run.lease.fencing_token == 0 and self.state.worker_failure_markers.contains(
            plugin_id, run.lease.operation_id
        ):
            return None
        return loaded if self.registry.snapshot().get(plugin_id) is loaded.registrations else None

    async def boot(self) -> tuple[LifecycleResult, ...]:
        async with self._lock:
            if self._booted:
                raise PluginStateError("plugin_boot_already_started")
            self._booted = True
            if self.safe_mode:
                self.registry.clear()
            await self.failures.recover_markers()
            results = []
            try:
                lease = await self.state.recover(
                    boot_generation=self.boot_generation, check_worker=self._check_worker_free
                )
                if lease is not None:
                    results.append(await self._advance(lease, recovered=True))
            except PluginStateError as error:
                if str(error) in {
                    "activation_busy",
                    "stale_activation_owner",
                    "stale_boot_generation",
                    "worker_in_use",
                }:
                    return ()
                raise
            if not self.safe_mode:
                processed = {r.plugin_id for r in results}
                self._deferred_boots.extend(
                    owner for owner in await self.state.active_ids() if owner not in processed
                )
                results.extend(await self._continue_boot())
            return tuple(results)

    async def _resume_boot(self) -> None:
        if self._deferred_boots:
            async with self._lock:
                if not self.closing:
                    await self._continue_boot()

    async def _continue_boot(self) -> list[LifecycleResult]:
        results = []
        while self._deferred_boots:
            owner = self._deferred_boots[0]
            with ExitStack() as claim:
                try:
                    claim.enter_context(worker_claim(self.state.pointers.root, owner))
                    lease = await self.state.begin_boot(owner, boot_generation=self.boot_generation)
                except ActivationBusy:
                    # Only a terminal startup write still owned by this host can unblock this queue.
                    if not self.failures.starting:
                        self._deferred_boots.clear()
                    break
                except PluginStateError as error:
                    if str(error) not in {
                        "plugin_not_active",
                        "stale_boot_generation",
                        "worker_in_use",
                        "worker_failure_pending",
                    }:
                        raise
                    self._deferred_boots.popleft()
                    continue
                self._deferred_boots.popleft()
                try:
                    results.append(await self._start(lease, previous_allowed=False, claim=claim))
                except PluginStateError as error:
                    if str(error) != "stale_activation_owner":
                        raise
                    self._deferred_boots.clear()
                    break
        return results

    def _check_worker_free(self, owner: str) -> None:
        with worker_claim(self.state.pointers.root, owner):
            return

    async def load_operator(self, plugin_id: str) -> None:
        """Use an existing ready release without taking ownership of its operation."""
        async with self._lock:
            if self.safe_mode or self.closing or plugin_id in self._loaded:
                return
            with ExitStack() as claim:
                claim.enter_context(worker_claim(self.state.pointers.root, plugin_id))
                binding = await self.state.operator_release(plugin_id)
                if binding is not None:
                    await self._start_operator(*binding, claim)

    async def _start_operator(
        self, lease: ActivationLease, record: RecordedPlugin, claim: ExitStack
    ) -> None:
        settings = await self._settings(record, inspect_only=True)
        loaded = await self.loader.start(
            record,
            self.builder(record, settings),
            self.registry,
            approved=ApprovedRelease.from_record(record),
        )
        published = False
        try:
            if (
                not loaded.available
                or loaded.record != record
                or await self._settings(record, inspect_only=True) != settings
                or await self.state.operator_release(lease.plugin_id) != (lease, record)
            ):
                raise PluginStateError("candidate_invalidated")
            self.registry.publish(loaded.registrations)
            self._loaded[lease.plugin_id] = RunningWorker(lease, loaded, claim.pop_all())
            published = True
        finally:
            if not published:
                self._withdraw_private(lease, loaded)
                await await_worker(self._cleanup_private(lease, loaded, warn=False))

    async def stage(self, lease: ActivationLease) -> LifecycleResult:
        """Continue admitted consent. The caller restarts the host after pending_restart."""
        async with self._lock:
            if lease.boot_generation != self.boot_generation:
                raise PluginStateError("stale_activation_owner")
            return await self._advance(lease, recovered=False)

    async def _advance(self, lease: ActivationLease, *, recovered: bool) -> LifecycleResult:
        try:
            phase = await activation_phase(self.state, lease, safe_mode=self.safe_mode)
        except TimeoutError:
            await self._withdraw(lease, run_hook=False)
            return await self._failed(lease, "configuration_unavailable")
        except PluginStateError as error:
            return await self._phase_failure(lease, error)
        maintenance = phase.action in {"disable", "remove"}
        if phase.privileged and not maintenance:
            await self._withdraw(lease, run_hook=False)
            return await self._failed(lease, "privileged_runtime")
        if self.safe_mode and not maintenance:
            # A staged candidate has not entered the helper. P04 restores its recorded
            # predecessor without importing either version during this safe boot.
            if phase.stage == "staged":
                return await self._failed(lease, "cancelled")
            return await self._failed(lease, "candidate_invalidated")
        if phase.stage == "starting" and maintenance and recovered:
            return await self._finish_maintenance(lease, phase)
        if phase.stage == "pending_restart":
            return await self._pending(lease, phase, recovered)
        if phase.stage not in {"staged", "migrating"}:
            raise PluginStateError("invalid_activation_stage")
        if not self.safe_mode and not await self._withdraw(lease, run_hook=not phase.privileged):
            return LifecycleResult(lease.plugin_id, "pending_restart", "drain_failed")
        if maintenance:
            try:
                await self.state.mark_pending_restart(lease)
            except PluginStateError as error:
                return await self._state_failure(lease, error)
        else:
            failure = await self._prepare_candidate(lease, phase)
            if failure is not None:
                return failure
        try:
            await self.state.publish_pointer(lease)
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        return LifecycleResult(lease.plugin_id, "pending_restart")

    async def _prepare_candidate(
        self, lease: ActivationLease, phase: Phase
    ) -> LifecycleResult | None:
        desired = phase.desired
        if desired is None:
            return await self._failed(lease, "candidate_invalidated")
        try:
            await self._settings(desired)
        except Exception:
            return await self._failed(lease, "configuration_unavailable", phase.action == "update")
        try:
            if phase.stage == "staged":
                await self.state.mark_migrating(lease)
            descriptor = desired.manifest.get("migrations")
            request = MigrationRequest(
                lease.operation_id,
                lease.plugin_id,
                desired.archive_sha256,
                desired.manifest_sha256,
                descriptor["head"] if descriptor else None,
                lease.generation,
                lease.boot_generation,
                lease.fencing_token,
            )
            graph = await self.migrate(request)
            await self.state.mark_pending_restart(lease, resolved_graph=graph)
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        except HelperError as error:
            if str(error) == "quarantine_required":
                return await self._failed(lease, "incompatible_schema")
            return await self._failed(lease, "migration_failed", phase.action == "update")
        except Exception:
            # A private transport without an acknowledged result cannot prove committed schema.
            return await self._failed(lease, "incompatible_schema")
        return None

    async def _pending(
        self, lease: ActivationLease, phase: Phase, recovered: bool
    ) -> LifecycleResult:
        try:
            await self.state.publish_pointer(lease)
            if (
                not recovered
                or phase.restart_boot is None
                or lease.boot_generation <= phase.restart_boot
            ):
                return LifecycleResult(lease.plugin_id, "pending_restart")
            await self.state.begin_start(lease)
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        if phase.action not in {"disable", "remove"}:
            with ExitStack() as claim:
                claim.enter_context(worker_claim(self.state.pointers.root, lease.plugin_id))
                return await self._start(
                    lease, previous_allowed=phase.action == "update", claim=claim
                )
        return await self._finish_maintenance(lease, phase)

    async def _finish_maintenance(self, lease: ActivationLease, phase: Phase) -> LifecycleResult:
        try:
            async with self.state.fenced(lease) as (_, owned):
                target = owned.target()
                if (
                    owned.operation.stage != "starting"
                    or owned.operation.action != phase.action
                    or target.archive_sha256 is not None
                    or self.state.pointers.read(lease.plugin_id) != target
                ):
                    raise PluginStateError("pointer_conflict")
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        if phase.action == "remove":
            try:
                await self.retire_code(lease)
            except HelperError as error:
                if str(error) == "candidate_in_use":
                    return LifecycleResult(lease.plugin_id, "pending_restart", "candidate_in_use")
                return await self._failed(lease, "retirement_failed")
            except Exception:
                return await self._failed(lease, "retirement_failed")
        try:
            await self.state.finish_ready(lease, target)
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        return LifecycleResult(
            lease.plugin_id, "disabled" if phase.action == "disable" else "removed"
        )

    async def _settings(
        self, record: RecordedPlugin, *, inspect_only: bool = False
    ) -> Mapping[str, JsonValue]:
        if inspect_only:
            scope = await self.configuration.scope(record.plugin_id, record.manifest)
            settings = await self.configuration.inspect(scope)
        else:
            settings = await self.configuration.read(record.plugin_id, record.manifest)
        present = [key for key, value in settings["secrets_present"].items() if value]
        if not configuration_requirements(record.manifest, settings["values"], present).ready:
            raise PluginStateError("configuration_unavailable")
        return settings["values"]

    def _check_start_open(self) -> None:
        if self.closing:
            raise asyncio.CancelledError(CancelReason.SHUTDOWN)

    async def _start(
        self,
        lease: ActivationLease,
        *,
        previous_allowed: bool,
        claim: ExitStack,
    ) -> LifecycleResult:
        self._check_start_open()
        candidate = asyncio.create_task(
            self._start_candidate(lease, previous_allowed=previous_allowed, claim=claim)
        )
        self._candidate = candidate
        try:
            return await candidate
        finally:
            self._candidate = None
            self._candidate_worker = None

    async def _start_candidate(
        self,
        lease: ActivationLease,
        *,
        previous_allowed: bool,
        claim: ExitStack,
    ) -> LifecycleResult:
        # The crash marker was committed by begin_boot or begin_start before resolving code.
        try:
            record = await self.state.boot_release(lease)
        except PluginStateError as error:
            return await self._state_failure(lease, error)
        try:
            settings = await self._settings(record)
            private = self.builder(record, settings)
        except (ValueError, OSError, SQLAlchemyError):
            return await self._failed(lease, "configuration_unavailable", previous_allowed)
        loaded = None
        failure: FailureCode = "worker_start_failed"
        try:
            loaded = await self.loader.start(
                record, private, self.registry, approved=ApprovedRelease.from_record(record)
            )
            self._candidate_worker = loaded
            if loaded.record != record or (
                loaded.registrations.plugin_id,
                loaded.registrations.version,
            ) != (record.plugin_id, record.version):
                raise PluginStateError("candidate_invalidated")
            self.registry.preflight(loaded.registrations)
            failure = "configuration_unavailable"
            if await self._settings(record) != settings:
                raise PluginStateError("configuration_unavailable")
            registrations = loaded.registrations

            def publish() -> None:
                nonlocal failure
                self._check_start_open()
                failure = "worker_start_failed"
                if loaded is None or not loaded.available:
                    raise WorkerUnavailable(WorkerCode.CRASHED)
                self.registry.publish(registrations)

            failure = "candidate_invalidated"
            # Publish after final fenced checks, before durable success. The host gates
            # dispatch on core readiness while this transaction commits.
            await self.state.finish_ready(
                lease, ActivePointer(record.generation, record.archive_sha256), publish=publish
            )
            self._check_start_open()
        except asyncio.CancelledError:
            # Cancellation during the readiness transaction has an unknown commit boundary.
            # Release private process resources and leave durable reconciliation to the next boot.
            self._withdraw_private(lease, loaded)
            if self.closing:
                if loaded is not None and self._candidate_worker is loaded:
                    await await_worker(loaded.abort())
            else:
                await await_worker(self._cleanup_private(lease, loaded, warn=False))
            raise
        except (
            WorkerUnavailable,
            PluginLoadError,
            PluginStateError,
            PluginValidationError,
            SQLAlchemyError,
            OSError,
        ) as error:
            self._withdraw_private(lease, loaded)
            stale = isinstance(error, PluginStateError) and str(error) == "stale_activation_owner"
            await await_worker(self._cleanup_private(lease, loaded, warn=not stale))
            if stale:
                raise
            if isinstance(error, CandidateStopFailed):
                try:
                    await self.state.record_warning(lease, "stop_failed")
                except (PluginStateError, SQLAlchemyError, *COMMIT_ERRORS):
                    logger.warning("PLUGIN_STOP_WARNING_UNRECORDED")
            if (
                isinstance(error, (PluginLoadError, PluginStateError))
                and str(error) == "candidate_invalidated"
            ):
                failure = "candidate_invalidated"
            if isinstance(error, WorkerUnavailable) and error.code != WorkerCode.OUTCOME_UNKNOWN:
                failure = cast(FailureCode, error.code.value)
            return await self._failed(lease, failure, previous_allowed)
        run = RunningWorker(lease, loaded, claim.pop_all())
        self._loaded[lease.plugin_id] = run
        self._candidate_worker = None
        self._watch(run)
        await self._changed()
        return LifecycleResult(lease.plugin_id, "active")

    def _withdraw_private(self, lease: ActivationLease, loaded: WorkerPlugin | None) -> None:
        if (
            loaded is not None
            and self.registry.snapshot().get(lease.plugin_id) is loaded.registrations
        ):
            self.registry.withdraw(lease.plugin_id)

    async def _cleanup_private(
        self, lease: ActivationLease, loaded: WorkerPlugin | None, *, warn: bool
    ) -> None:
        try:
            await self.drain(lease.plugin_id)
        except (ValueError, TimeoutError):
            self._drain_failed.add(lease.plugin_id)
            if warn:
                await self.state.record_warning(lease, "drain_failed")
        finally:
            if loaded is not None:
                outcome = await loaded.close()
                if warn and outcome is not None:
                    await self.state.record_warning(lease, "stop_failed")

    async def _phase_failure(
        self, lease: ActivationLease, error: PluginStateError
    ) -> LifecycleResult:
        if str(error) == "candidate_configuration_pending":
            # The unprepared candidate never entered migration. Keep its predecessor.
            return await self._failed(lease, "configuration_unavailable")
        if str(error) != "release_evidence_missing":
            raise error
        if not self.safe_mode:
            await self._withdraw(lease, run_hook=False)
        return await self._failed(lease, "candidate_invalidated")

    async def _state_failure(
        self, lease: ActivationLease, error: PluginStateError
    ) -> LifecycleResult:
        if str(error) in {"stale_activation_owner", "activation_busy"}:
            raise error
        if str(error) == "privileged_runtime":
            failure: FailureCode = "privileged_runtime"
        elif str(error) in {"pointer_conflict", "activation_not_published"}:
            failure = "pointer_conflict"
        elif str(error) == "incompatible_schema" or str(error).startswith(
            ("applied_", "migration_")
        ):
            failure = "incompatible_schema"
        else:
            failure = "candidate_invalidated"
        return await self._failed(lease, failure)

    async def _failed(
        self, lease: ActivationLease, failure: FailureCode, previous_allowed: bool = False
    ) -> LifecycleResult:
        restored = await self.failures.finish_start(FailedStart(lease, failure, previous_allowed))
        if restored is None:
            return LifecycleResult(lease.plugin_id, "failed", failure)
        # Quarantine can discover a newer pointer and record a more specific failure.
        outcome = await self.state.status(lease.operation_id)
        if outcome is None or outcome["status"] not in {"failed", "cancelled"}:
            raise PluginStateError("stale_activation_owner")
        status: Status = (
            "pending_restart"
            if restored
            else ("cancelled" if outcome["status"] == "cancelled" else "failed")
        )
        return LifecycleResult(lease.plugin_id, status, outcome["error_code"])

    async def _changed(self) -> None:
        if self.registrations_changed is not None:
            await self.registrations_changed()

    def _watch(self, run: RunningWorker) -> None:
        owner = run.lease.plugin_id

        def withdraw() -> bool:
            if self.closing or self._loaded.get(owner) is not run:
                return False
            self._loaded.pop(owner)
            self._withdraw_private(run.lease, run.worker)
            return True

        async def cleanup() -> None:
            try:
                # The closed channel wakes requests and interrupts reverse SDK calls.
                # Let consumers settle the terminal result before releasing ownership.
                await self.drain(owner, cancel=False)
            except (ValueError, TimeoutError):
                self._drain_failed.add(owner)
            finally:
                run.claim.close()
            await self._changed()

        run.watch = self.failures.watch(run.lease, run.worker, withdraw, cleanup)

    async def _withdraw(self, lease: ActivationLease, *, run_hook: bool) -> bool:
        owner = lease.plugin_id
        self.registry.withdraw(owner)
        if owner in self._drain_failed:
            return False
        run = self._loaded.pop(owner, None)
        if run is None:
            try:
                self._check_worker_free(owner)
                return True
            except PluginStateError as error:
                if str(error) != "worker_in_use":
                    raise
                await self.state.record_warning(lease, "drain_failed")
                return False
        stop = asyncio.create_task(run.stop(self.drain, run_hook=run_hook))
        self._withdrawing = run, stop

        async def await_stop() -> tuple[bool, bool]:
            return await stop

        try:
            drained, stopped = await await_worker(await_stop())
        finally:
            self._withdrawing = None
        await self._changed()
        if not drained:
            self._drain_failed.add(owner)
            await self.state.record_warning(lease, "drain_failed")
        if not stopped:
            await self.state.record_warning(lease, "stop_failed")
        return drained

    def close_admissions(self) -> None:
        self.closing = True
        self.registry.clear()

    async def shutdown(self, *, deadline: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        end = deadline if deadline is not None else loop.time() + SHUTDOWN_SECONDS
        # Ownership transfers without an await. Migration and DB work may still hold
        # the lifecycle lock, but the published processes belong to this shutdown.
        self.close_admissions()
        runs = tuple(self._loaded.values())
        self._loaded.clear()
        candidate = self._candidate
        candidate_worker, self._candidate_worker = self._candidate_worker, None
        withdrawing = self._withdrawing
        if candidate is not None and not candidate.cancelling():
            candidate.cancel(CancelReason.SHUTDOWN)
        try:
            async with asyncio.TaskGroup() as group:
                stops = [group.create_task(run.stop(self.drain, deadline=end)) for run in runs]
                if candidate_worker is not None:
                    group.create_task(candidate_worker.abort())
                if withdrawing is not None:
                    group.create_task(self._finish_withdrawal(*withdrawing, deadline=end))
            try:
                async with asyncio.timeout_at(end):
                    for run, stop in zip(runs, stops, strict=True):
                        _, stopped = stop.result()
                        if not stopped and loop.time() < end:
                            await self.state.record_warning(
                                run.lease, "stop_failed", record=run.worker.record
                            )
            except TimeoutError:
                logger.warning("PLUGIN_STOP_AUDIT_TIMEOUT")
        finally:
            await self.failures.close(end)
            if candidate is not None:
                await asyncio.wait((candidate,), timeout=max(0, end - loop.time()))

    async def _finish_withdrawal(
        self, run: RunningWorker, stop: asyncio.Task[tuple[bool, bool]], *, deadline: float
    ) -> None:
        loop = asyncio.get_running_loop()
        done, _ = await asyncio.wait((stop,), timeout=max(0, deadline - 1 - loop.time()))
        if not done:
            # The maintenance drain began with a different deadline. Preserve its
            # durable slot for recovery and collect its worker under this deadline.
            stop.cancel(CancelReason.SHUTDOWN)
            await run.worker.abort()
            await asyncio.wait((stop,), timeout=max(0, deadline - loop.time()))
