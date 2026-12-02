"""Own START's optional managed-work leases until the startup hook returns."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Protocol, cast, runtime_checkable

from app.core.plugin_sdk_schema import Op
from app.core.plugin_wire import Kind, ReplyCode
from app.core.plugin_wire_values import WireError
from app.services.operations.plugin_process_watch import RequestScope, Response

type WorkLease = Callable[[], AbstractAsyncContextManager[None]]


class WorkRuntime(Protocol):
    def reserve_remote_work(self, plugin_id: str) -> AbstractAsyncContextManager[None]: ...


@runtime_checkable
class RuntimeWork(Protocol):
    @property
    def runtime(self) -> WorkRuntime: ...

    @property
    def plugin_id(self) -> str: ...


def runtime_work_lease(work: object) -> WorkLease | None:
    if not isinstance(work, RuntimeWork):
        return None
    return lambda: work.runtime.reserve_remote_work(work.plugin_id)


class StartupWork:
    def __init__(self, lease: WorkLease | None):
        self.lease = lease
        self.stack = AsyncExitStack()
        self.next_id = 1
        self.active: dict[int, AbstractAsyncContextManager[None]] = {}

    async def handle(self, scope: RequestScope) -> Response:
        frame = scope.frame
        value = None
        if frame.kind is not Kind.SDK or frame.payload["args"] != {}:
            raise WireError()
        if frame.payload["op"] == Op.WORK_ACQUIRE and "handle" not in frame.payload:
            if self.lease is None:
                return Response(Kind.ERR, {"code": ReplyCode.SDK_UNAVAILABLE.value})
            if len(self.active) >= 4:
                return Response(Kind.ERR, {"code": ReplyCode.RUNTIME_CAPACITY.value})
            resource = self.lease()
            try:
                await resource.__aenter__()
            except ValueError as exc:
                if exc.args not in (("runtime_capacity",), ("plugin_unavailable",)):
                    raise
                return Response(Kind.ERR, {"code": ReplyCode(exc.args[0]).value})
            value = self.next_id
            self.next_id += 1
            self.active[value] = resource
            self.stack.push_async_callback(self.release, value)
        elif frame.payload["op"] == Op.WORK_RELEASE and "handle" in frame.payload:
            ident = cast(int, frame.payload["handle"])
            if ident not in self.active:
                raise WireError()
            await self.release(ident)
        else:
            raise WireError()
        return Response(Kind.OK, {"value": value})

    async def release(self, ident: int) -> None:
        resource = self.active.pop(ident, None)
        if resource is not None:
            await resource.__aexit__(None, None, None)
