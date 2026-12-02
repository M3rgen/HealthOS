"""Execute reverse SDK requests in the task that owns the host CALL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any, cast

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core import plugin_evidence_codec as evidence
from app.core import plugin_sdk as sdk
from app.core import plugin_sdk_values as values
from app.core.plugin_callback_values import CALL_VALUE_LIMIT, WireError
from app.core.plugin_dispatch_errors import (
    CallbackFailed,
    CancelledAfterCommit,
    OutcomeUnknown,
    WorkerCapacity,
    WorkerUnavailable,
)
from app.core.plugin_dispatch_port import BrokerContext
from app.core.plugin_sdk_protocol import (
    CheckoutUnavailable,
    SdkError,
    request_in,
    result_out,
    transfer_limit,
)
from app.core.plugin_sdk_schema import CALL_FIELDS, HANDLE_OPS, HEALTH_READ_OPS, STREAM_OPS, Op
from app.core.plugin_sdk_transfer import (
    Transfers,
    encode_value,
    inline,
    is_transfer,
    pull_value,
)
from app.core.plugin_validation import PluginValidationError
from app.core.plugin_wire import Frame, Json, Kind, Payload, ReplyCode, WorkerCode
from app.core.plugin_wire_values import MAX_CHUNK
from app.db.dialect import database, first_plugin_checkout
from app.db.plugin_commit import COMMIT_ERRORS
from app.db.plugin_connection_credits import (
    ConnectionCredits,
    checkout_deadline,
    connection_credits,
)
from app.plugin_context import Database, Transaction
from app.plugin_dispatch_streams import CallbackExchange
from app.plugin_health_context import (
    BoundHealth,
    BoundHealthMetrics,
    HealthReadLimits,
    health_read_limits,
)
from app.plugin_sdk_broker_payload import admitted_payload
from app.plugin_sdk_broker_ports import (
    DATABASE_PORTS,
    DB_COMMANDS,
    PORT_ERRORS,
    HostPort,
    WorkLease,
    bind_ports,
    error_reply,
    port_error,
    writable_ports,
)
from app.plugin_sdk_broker_streams import archive_stream, stream_operation
from app.plugin_sdk_broker_transactions import (
    CommitState,
    PortDeadlines,
    checked_out_unit,
    independent_port,
    opaque_unit,
)
from app.services.archive.plugin_records import PluginArchive, PluginArchiveBatch
from app.services.interpretation.plugin_metrics import BoundMetrics, metric_database_steps
from app.services.operations.plugin_process_watch import (
    RequestScope,
    Response,
)
from app.services.operations.plugin_transaction_handles import (
    HandleKind,
    HandleSequence,
    TransactionHandles,
    borrowed_savepoint,
)
from app.services.providers.plugin_ingress import IngressArchive
from app.services.synchronization.plugin_runtime import ManagedWork, admission_timer_expired

type HostRequest = Callable[..., Awaitable[Frame]]
_HANDLES = HandleSequence()


@dataclass(frozen=True, slots=True)
class SdkBrokerResources:
    borrowed_session: AsyncSession | None = None
    borrowed_transaction: sdk.Transaction | None = None
    borrowed_batch: sdk.ArchiveBatch | None = None
    credits: ConnectionCredits | None = None
    work_lease: WorkLease | None = None
    setup_work_lease: WorkLease | None = None


def _borrowed_unit(
    archive: object,
    resources: SdkBrokerResources,
) -> AsyncSession | None:
    transaction = resources.borrowed_transaction
    sessions = [
        resources.borrowed_session,
        archive.unit if isinstance(archive, IngressArchive) else None,
        transaction.session if isinstance(transaction, Transaction) else None,
        getattr(resources.borrowed_batch, "session", None),
    ]
    active_sessions = [session for session in sessions if session is not None]
    if not active_sessions:
        return None
    unit = active_sessions[0]
    if any(session is not unit for session in active_sessions) or not unit.in_transaction():
        raise SdkError("invalid_plugin_transaction")
    return unit


class SdkBroker:
    """One invocation. Construct and enter it in the task that sends its CALL."""

    def __init__(
        self,
        call: BrokerContext,
        *,
        deadline: float,
        sequence: HandleSequence | None = None,
        resources: SdkBrokerResources | None = None,
        exchange: CallbackExchange | None = None,
    ) -> None:
        resources = resources or SdkBrokerResources()
        self.call, self.deadline = call, deadline
        self.exchange = exchange
        self.ports = bind_ports(call)
        self._writes = writable_ports(call)
        self.db: Any = getattr(call, "db", None)
        self.archive: Any = getattr(call, "archive", None)
        self.operation = getattr(call, "operation", None)
        self._body: bytes = getattr(call, "body", b"")
        self.unit = _borrowed_unit(self.archive, resources)
        self.sessions = getattr(self.db, "sessions", None) or getattr(
            self.archive, "sessions", None
        )
        self.engine: AsyncEngine | None = self.sessions.kw.get("bind") if self.sessions else None
        self.credits = resources.credits or (
            connection_credits(self.sessions) if self.sessions is not None else None
        )
        call_work = self._work_lease(resources.work_lease)
        self.work_lease = call_work or resources.setup_work_lease
        self.call_work = call_work is not None
        self.handles = TransactionHandles(
            sequence or _HANDLES, self._expired, borrowed=self.unit is not None
        )
        self._db_finished = 0.0
        self._db_in_progress = False
        self.external_handles = self._adopt(resources)
        self.outgoing = Transfers()
        self.owner = asyncio.current_task()
        self.active = False
        self.used = False
        self.sdk_scope: RequestScope | None = None
        self._call_id: int | None = None
        self._health_result = self._result_access()
        self._caps = self._capabilities()
        self.commits = CommitState()
        self._checkout_rejected = False
        self._faulted = False

    def _adopt(self, resources: SdkBrokerResources) -> dict[str, int]:
        handles: dict[str, int] = {}
        if resources.borrowed_transaction is not None:
            handles["transaction"] = self.handles.adopt(
                HandleKind.TRANSACTION, resources.borrowed_transaction
            )
        if resources.borrowed_batch is not None:
            handles["batch"] = self.handles.adopt(
                HandleKind.BATCH, resources.borrowed_batch, parent=handles.get("transaction")
            )
        return handles

    def _work_lease(self, override: WorkLease | None) -> WorkLease | None:
        work = getattr(self.call, "work", None)
        if override is not None:
            return override
        if isinstance(work, ManagedWork):
            return lambda: work.runtime.reserve_remote_work(work.plugin_id)
        return None

    def _result_access(self) -> str | None:
        metrics = getattr(self.call, "metrics", None)
        if not callable(getattr(metrics, "result", None)):
            return None
        access = getattr(metrics, "access", None)
        if access is not None:
            if not access.unified_reads or not access.active():
                return "read_context_unavailable"
            if not access.declared:
                return "health_declaration_required"
        return "bound"

    def _capabilities(self) -> frozenset[Op]:
        caps = set(self.ports)
        if callable(getattr(self.db, "transaction", None)):
            caps.update((Op.TX_OPEN, Op.TX_EXECUTE, Op.TX_END))
        if callable(getattr(self.archive, "batch", None)):
            caps.update((Op.BATCH_OPEN, Op.BATCH_APPEND, Op.BATCH_PROJECT, Op.BATCH_END))
        if "batch" in self.external_handles:
            caps.update((Op.BATCH_APPEND, Op.BATCH_PROJECT))
        if "transaction" in self.external_handles:
            caps.add(Op.TX_EXECUTE)
        if callable(getattr(self.archive, "replay", None)):
            caps.update((Op.REPLAY_OPEN, Op.REPLAY_NEXT, Op.REPLAY_CLOSE))
        if self.exchange is not None and callable(getattr(self.archive, "append_stream", None)):
            caps.add(Op.ARCHIVE_STREAM)
        if self.work_lease is not None:
            caps.update((Op.WORK_ACQUIRE, Op.WORK_RELEASE))
        return frozenset(caps)

    def context(self) -> Payload:
        """Opaque descriptor for the worker factory. Capabilities are informational."""
        document: Payload = {
            "plugin_id": self.call.plugin_id,
            "caps": [op.value for op in sorted(self._caps)],
            "metrics_result": self._health_result,
            "handles": values.plain(self.external_handles),
            "metrics_window": callable(
                getattr(getattr(self.call, "metrics", None), "result", None)
            ),
        }
        for key in CALL_FIELDS:
            if hasattr(self.call, key):
                document[key] = values.plain(getattr(self.call, key))
        if self.work_lease is not None:
            document["call_work"] = self.call_work
        if hasattr(self.call, "body"):
            document["body"] = (
                self.outgoing.open(self._body, encoding="bytes")
                if self.exchange is not None and len(self._body) > MAX_CHUNK
                else values.bytes_out(self._body)
            )
        if hasattr(self.call, "operation"):
            document["operation"] = (
                None
                if self.operation is None
                else {
                    "id": self.operation.id,
                    "cancelled": bool(self.operation.cancelled),
                }
            )
        if callable(getattr(self.call, "download", None)):
            document["download"] = True
        if callable(getattr(self.archive, "append_stream", None)):
            document["archive_stream"] = True
        return document

    def _expired(self) -> None:
        if self.active and self.owner is not None:
            self.owner.cancel(self)

    @asynccontextmanager
    async def scope(self) -> AsyncIterator[SdkBroker]:
        if self.used or self.owner is not asyncio.current_task():
            raise SdkError("sdk_unavailable")
        self.used = self.active = True
        try:
            async with AsyncExitStack() as stack:
                if self.unit is not None:
                    await stack.enter_async_context(
                        database(self.unit).plugin_connection_scope(self.unit)
                    )
                    await database(self.unit).plugin_borrowed_transaction(self.unit)
                    await stack.enter_async_context(
                        borrowed_savepoint(self.unit, deadline=self.deadline)
                    )
                self.handles.watch()
                try:
                    yield self
                finally:
                    self.active = False
                    self.outgoing.close()
                    try:
                        if self.exchange is not None:
                            await self.exchange.close()
                    finally:
                        dirty = await self.handles.finish()
                if dirty or self._faulted:
                    raise SdkError("transaction_closed")
        except asyncio.CancelledError as error:
            if error.args != (self,) or self.owner is None:
                raise
            self.owner.uncancel()
            raise SdkError("transaction_idle") from None
        except DBAPIError as error:
            raise SdkError(database(self.sessions).plugin_sql_error(error)) from None
        finally:
            self.active = False

    async def invoke(
        self,
        request: HostRequest,
        payload: Payload,
        *,
        policy: bool = False,
        decode: Callable[[Frame], Any] | None = None,
    ) -> Any:
        """Run CALL via PluginProcess.request or the current inbound SDK scope."""
        in_flight = False
        try:
            async with self.scope():
                document = self._call_payload(payload, policy)
                if asyncio.get_running_loop().time() >= self.deadline:
                    raise WorkerCapacity()
                in_flight = True
                response = await request(
                    Kind.CALL,
                    document,
                    deadline=self.deadline,
                    handler=self.handle,
                )
                in_flight = False
                if self.commits.unknown:
                    raise OutcomeUnknown() from None
                if (
                    self._checkout_rejected
                    and self.exchange is not None
                    and self.exchange.input_error is None
                    and response.kind is Kind.ERR
                    and response.payload["code"] == ReplyCode.CHECKOUT_UNAVAILABLE
                ):
                    if self.may_have_committed:
                        raise OutcomeUnknown() from None
                    raise WorkerCapacity(ReplyCode.TRANSACTION_BUSY)
                if decode is not None:
                    return decode(response)
                if response.kind is Kind.ERR and self.unit is not None:
                    # A terminal error must roll back a borrowed delivery unit.
                    raise _CallbackRejected(response)
                return response
        except _CallbackRejected as error:
            return error.frame
        except asyncio.CancelledError as error:
            if admission_timer_expired():
                timeout = WorkerUnavailable(WorkerCode.TIMEOUT)
                if self.may_have_committed:
                    raise OutcomeUnknown(timeout) from None
                if in_flight:
                    raise timeout from None
                raise WorkerCapacity() from None
            if self.may_have_committed and not isinstance(error, CancelledAfterCommit):
                raise CancelledAfterCommit(error) from None
            raise
        except OutcomeUnknown:
            raise
        except WorkerUnavailable as error:
            if self.may_have_committed:
                raise OutcomeUnknown(error) from None
            raise

    def _call_payload(self, payload: Payload, policy: bool) -> Payload:
        data = {**payload, "context": None if policy else self.context()}
        if self.exchange is None or inline(Kind.CALL, data):
            return data
        args, context = data["args"], data["context"]
        if args:
            data["args"] = self.outgoing.open(encode_value(args, CALL_VALUE_LIMIT))
        if context is not None and not inline(Kind.CALL, data):
            data["context"] = self.outgoing.open(encode_value(context, CALL_VALUE_LIMIT))
        return data

    async def handle(self, scope: RequestScope) -> Response:
        frame = scope.frame
        if not self.active or frame.parent is None:
            return error_reply(ReplyCode.SDK_UNAVAILABLE)
        if asyncio.current_task() is not self.owner:
            return error_reply(ReplyCode.TRANSACTION_BUSY)
        try:
            if self._call_id is None:
                self._call_id = frame.parent
            self.handles.bind(frame.epoch, self._call_id)
            if frame.kind in (Kind.NEXT, Kind.CLOSE):
                return await self._serve_transfer(frame)
            if frame.kind is not Kind.SDK:
                raise WireError()
            parent = self.sdk_scope
            self.sdk_scope = scope
            try:
                return await self._handle_sdk(scope)
            finally:
                self.sdk_scope = parent
        except PORT_ERRORS as error:
            return port_error(error)
        except WorkerCapacity as error:
            return error_reply(error.code)
        except PluginValidationError:
            return error_reply(ReplyCode.RECORD_INVALID)
        except (PoolTimeout, *COMMIT_ERRORS) as error:
            if self.handles.has_database or self.unit is not None:
                self._faulted = True
            return port_error(sdk.SqlError(database(self.sessions).plugin_sql_error(error)))

    async def _serve_transfer(self, frame: Frame) -> Response:
        if self.exchange is not None and frame.payload["stream"] == 2**53 - 1:
            reply = await self.exchange.input(frame.kind, frame.payload)
        else:
            reply = Response(*self.outgoing.serve(frame))
        if self.unit is not None and reply.kind is Kind.DATA:
            with self.handles.borrowed_activity():
                return reply
        return reply

    async def _handle_sdk(self, scope: RequestScope) -> Response:
        frame = scope.frame
        try:
            op = Op(frame.payload["op"])
        except ValueError:
            raise WireError() from None
        if self._faulted:
            return error_reply(ReplyCode.TRANSACTION_CLOSED)
        if op in STREAM_OPS and self.exchange is None:
            return error_reply(ReplyCode.SDK_STREAM_REQUIRED)
        if op in STREAM_OPS - {Op.ARCHIVE_STREAM}:
            return await self._serve_sdk(scope, op)
        if op not in self._caps:
            return error_reply(ReplyCode.SDK_UNAVAILABLE)
        if op not in (DB_COMMANDS | self._writes):
            return await self._serve_sdk(scope, op)
        if self._db_in_progress or frame.received_at < self._db_finished:
            return error_reply(ReplyCode.TRANSACTION_BUSY)
        self._db_in_progress = True
        try:
            with self.handles.borrowed_activity():
                return await self._serve_sdk(scope, op)
        finally:
            self._db_in_progress = False
            self._db_finished = monotonic()

    async def _serve_sdk(self, scope: RequestScope, op: Op) -> Response:
        try:
            return await self._execute_sdk(scope, op)
        except CheckoutUnavailable:
            if self.exchange is not None:
                self._checkout_rejected = True
                return error_reply(ReplyCode.CHECKOUT_UNAVAILABLE)
            return error_reply(ReplyCode.TRANSACTION_BUSY)
        except PORT_ERRORS as error:
            self._faulted |= self.commits.unknown
            return port_error(error, op=op, typed=self.exchange is not None)
        except CallbackFailed:
            self._faulted |= self.commits.unknown
            return error_reply(ReplyCode.CALLBACK_FAILED)

    async def _execute_sdk(self, scope: RequestScope, op: Op) -> Response:
        frame = scope.frame
        ident = cast(int | None, frame.payload.get("handle"))
        if (ident is not None) != (op in HANDLE_OPS):
            raise WireError()

        async def pull(kind: Kind, payload: Payload) -> Frame:
            return await scope.request(kind, payload, deadline=scope.deadline, handler=self.handle)

        raw = frame.payload["args"]
        if is_transfer(raw):
            raw = await pull_value(raw, transfer_limit(op, reply=False), pull)
        try:
            args = request_in(op, raw)
        except evidence.WireError:
            raise WireError() from None
        if op is Op.ARCHIVE_STREAM:
            if self.unit is not None:
                raise SdkError("webhook_stream_unsupported")
            async with self._checkout() as checkout:
                result = await independent_port(
                    partial(archive_stream, self.archive, self.operation, args, pull),
                    PortDeadlines(checkout, self._deadline()),
                    self.commits,
                    engine=self.engine,
                    durable=True,
                    delivery=False,
                )
            return self._prepare_reply(op, result, args)
        if op in STREAM_OPS:
            result = await stream_operation(self.exchange, self.operation, op, args, pull)
            return self._prepare_reply(op, result, args)
        if op is Op.ARCHIVE_PAYLOAD and isinstance(args["body"], dict):
            async with admitted_payload(self.archive, args["body"], pull) as (port, body):
                args["body"] = body
                result = await self._port_call(op, args, port=port)
                return self._prepare_reply(op, result, args)
        if op is Op.ARCHIVE_RECORDS and Op.BATCH_OPEN in self._caps:
            if self.unit is not None and not isinstance(self.archive, IngressArchive):
                raise SdkError("transaction_busy")
            return await self._append_records(args)
        result = await self._dispatch(op, ident, args)
        try:
            return self._prepare_reply(op, result, args)
        except SdkError:
            if op is Op.BATCH_APPEND:
                self._faulted = True
            raise

    def _prepare_reply(self, op: Op, result: Any, args: dict[str, Any]) -> Response:
        try:
            encoded = result_out(op, result, args)
            payload: Payload = {"value": encoded}
            if inline(Kind.OK, payload):
                return Response(Kind.OK, payload)
            data = encode_value(encoded, transfer_limit(op, reply=True))
            return Response(Kind.OK, {"value": self.outgoing.open(data)})
        except (evidence.WireError, WireError):
            raise SdkError("sdk_payload_budget") from None

    def _deadline(self) -> float:
        return min(self.deadline, self.sdk_scope.deadline) if self.sdk_scope else self.deadline

    @asynccontextmanager
    async def _checkout(self, *, passing: bool = False) -> AsyncIterator[float]:
        if self.handles.has_database:
            raise SdkError("transaction_busy")
        if self.credits is None:
            yield checkout_deadline(self._deadline())
        else:
            async with self.credits.take(self._deadline(), passing=passing) as deadline:
                yield deadline

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[sdk.Transaction]:
        if not isinstance(self.db, Database):
            if self.unit is not None:
                raise SdkError("transaction_busy")
            async with (
                self._checkout() as checkout,
                opaque_unit(
                    self.db.transaction(),
                    checkout,
                    self._deadline(),
                    self.commits,
                    engine=self.engine,
                    writable=not getattr(self.db, "readonly", False),
                ) as tx,
            ):
                yield tx
            return
        async with AsyncExitStack() as stack:
            session = self.unit
            if session is None:
                deadline = await stack.enter_async_context(self._checkout())
                session = await stack.enter_async_context(
                    checked_out_unit(
                        self.db.sessions(), deadline, self.commits, readonly=self.db.readonly
                    )
                )
                await stack.enter_async_context(database(session).plugin_connection_scope(session))
            else:
                await stack.enter_async_context(borrowed_savepoint(session))
            tx = await stack.enter_async_context(self.db.use(session, deadline=self._deadline()))
            await database(session).plugin_transaction_limits(session, self._deadline())
            yield tx

    @asynccontextmanager
    async def _batch(self, transaction: sdk.Transaction | None) -> AsyncIterator[sdk.ArchiveBatch]:
        if transaction is not None:
            async with self.archive.batch(transaction=transaction) as batch:
                yield batch
        elif self.handles.has_database:
            raise SdkError("transaction_busy")
        elif self.unit is not None and isinstance(self.archive, IngressArchive):
            async with borrowed_savepoint(self.unit), self.archive.batch() as batch:
                yield batch
        elif (
            isinstance(self.db, Database)
            and isinstance(self.archive, PluginArchive)
            and self.archive.transaction_session is not None
        ):
            async with self._transaction() as tx, self.archive.batch(transaction=tx) as batch:
                yield batch
        elif type(self.archive) is PluginArchive:
            async with (
                self._checkout() as deadline,
                checked_out_unit(self.archive.sessions(), deadline, self.commits) as session,
                database(session).plugin_connection_scope(session),
            ):
                await database(session).plugin_transaction_limits(session, self._deadline())
                yield PluginArchiveBatch(self.archive, session)
        else:
            async with (
                self._checkout() as checkout,
                opaque_unit(
                    self.archive.batch(),
                    checkout,
                    self._deadline(),
                    self.commits,
                    engine=self.engine,
                ) as batch,
            ):
                yield batch

    async def _end(self, ident: int, kind: HandleKind, *, ok: bool) -> None:
        try:
            await self.handles.end(ident, kind, ok=ok)
        except SdkError as error:
            if error.args == ("transaction_busy",):
                self._faulted = True
                await self.handles.finish()
            raise

    @property
    def may_have_committed(self) -> bool:
        """The caller must reconcile durable identities after a lost terminal ACK."""
        return self.commits.may_have_committed

    async def _dispatch(self, op: Op, ident: int | None, args: dict[str, Any]) -> Any:
        match op:
            case Op.TX_OPEN:
                if self.handles.has_database:
                    raise SdkError("transaction_busy")
                return await self.handles.open(HandleKind.TRANSACTION, self._transaction())
            case Op.BATCH_OPEN:
                parent = args["transaction"]
                if parent is None:
                    return await self.handles.open(HandleKind.BATCH, self._batch(None))
                async with self.handles.command(parent, HandleKind.TRANSACTION) as tx:
                    return await self.handles.open(HandleKind.BATCH, self._batch(tx), parent=parent)
            case Op.REPLAY_OPEN:
                parent = args.pop("transaction")
                async with self.handles.command(parent, HandleKind.TRANSACTION) as tx:
                    rows = self.archive.replay(transaction=tx, **args)
                    return await self.handles.open(HandleKind.REPLAY, aclosing(rows), parent=parent)
            case Op.WORK_ACQUIRE:
                if self.work_lease is None:
                    raise SdkError("sdk_unavailable")
                return await self.handles.open(HandleKind.WORK, self.work_lease())
        if ident is not None:
            return await self._handle_command(op, ident, args)
        return await self._port_call(op, args)

    async def _handle_command(self, op: Op, ident: int, args: dict[str, Any]) -> Any:
        match op:
            case Op.TX_EXECUTE:
                async with self.handles.command(ident, HandleKind.TRANSACTION) as tx:
                    return await tx.execute(**args)
            case Op.TX_END:
                await self._end(ident, HandleKind.TRANSACTION, **args)
            case Op.BATCH_APPEND | Op.BATCH_PROJECT:
                async with self.handles.command(ident, HandleKind.BATCH) as batch:
                    if op is Op.BATCH_APPEND:
                        return await batch.append_records(**args)
                    await batch.project(**args)
            case Op.BATCH_END:
                await self._end(ident, HandleKind.BATCH, **args)
            case Op.REPLAY_NEXT:
                async with self.handles.command(ident, HandleKind.REPLAY) as replay:
                    return await anext(replay, None)
            case Op.REPLAY_CLOSE:
                await self.handles.end(ident, HandleKind.REPLAY, ok=True)
            case Op.WORK_RELEASE:
                await self.handles.end(ident, HandleKind.WORK, ok=True)
            case _:
                raise WireError()

    async def _port_call(
        self, op: Op, args: dict[str, Any], *, port: HostPort | None = None
    ) -> Any:
        port = port or self.ports[op]
        if op is Op.METRICS_REFRESH and Op.METRICS_HISTORY not in self._caps:
            if args.pop("window") is not None:
                raise SdkError("sdk_unavailable")
        if op is Op.ARCHIVE_PAYLOAD and args["body"] is None:
            args["body"] = self._body
        shared = (
            self.unit is not None
            and isinstance(self.archive, IngressArchive)
            and op in (Op.ARCHIVE_PAYLOAD, Op.ARCHIVE_RECORDS)
        )
        durable = op in self._writes
        if self.unit is not None and durable and not shared:
            raise SdkError("transaction_busy")
        if shared or op not in (DATABASE_PORTS | self._writes):
            return await port(**args)
        if op in HEALTH_READ_OPS and isinstance(getattr(port, "__self__", None), BoundHealth):
            if self.handles.has_database:
                raise SdkError("transaction_busy")
            with health_read_limits(HealthReadLimits(self._deadline(), self._health_checkout)):
                return await port(**args)
        if op is Op.METRICS_REFRESH and isinstance(
            getattr(port, "__self__", None), (BoundHealthMetrics, BoundMetrics)
        ):
            if self.handles.has_database:
                raise SdkError("transaction_busy")
            with metric_database_steps(self._metric_database):
                return await port(**args)
        async with self._checkout(passing=op is Op.METRICS_REFRESH) as checkout:
            return await independent_port(
                partial(port, **args),
                PortDeadlines(checkout, self._deadline()),
                self.commits,
                engine=self.engine,
                durable=durable,
                delivery=op is Op.HTTP_REQUEST,
            )

    async def _metric_database[T](
        self, operation: Callable[[], Awaitable[T]], *, durable: bool
    ) -> T:
        async with self._checkout() as checkout:
            return await independent_port(
                operation,
                PortDeadlines(checkout, self._deadline()),
                self.commits,
                engine=self.engine,
                durable=durable,
                delivery=False,
            )

    @asynccontextmanager
    async def _health_checkout(self):
        async with self._checkout() as checkout:
            limits = (
                database(self.engine).plugin_port_limits(self.engine, self._deadline())
                if self.engine is not None
                else nullcontext()
            )
            with limits:
                async with first_plugin_checkout(self.engine, checkout):
                    yield

    async def _append_records(self, args: dict[str, Any]) -> Response:
        reply: Response | None = None
        committed = False
        try:
            async with self._batch(None) as batch:
                result = await batch.append_records(**args)
                reply = self._prepare_reply(Op.ARCHIVE_RECORDS, result, args)
            committed = True
            return reply
        finally:
            if not committed and reply is not None:
                value = cast(Json, reply.payload["value"])
                if is_transfer(value):
                    self.outgoing.discard(cast(int, cast(Payload, value)["stream"]))


class _CallbackRejected(RuntimeError):
    def __init__(self, frame: Frame) -> None:
        self.frame = frame
