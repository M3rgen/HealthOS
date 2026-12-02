"""Fixed failure classes shared by the dispatch implementations and their callers."""

import asyncio

from app.core.plugin_wire import ReplyCode, WorkerCode


class RequiredReaderFailed(RuntimeError):
    """The required reader returned a callback failure."""


class CallbackFailed(RuntimeError):
    """A fixed diagnostic for callback errors without a public domain type."""

    def __init__(self, code: ReplyCode):
        self.code = code
        super().__init__(code.value)


class WorkerUnavailable(RuntimeError):
    def __init__(self, code: WorkerCode) -> None:
        self.code = code
        super().__init__(code.value)


class WorkerCapacity(RuntimeError):
    def __init__(self, code: ReplyCode = ReplyCode.RUNTIME_CAPACITY) -> None:
        self.code = code
        super().__init__(code.value)


class OutcomeUnknown(WorkerUnavailable):
    """A commit may have succeeded before transport failure became observable."""

    outcome = "outcome_unknown"

    def __init__(self, cause: WorkerUnavailable | None = None) -> None:
        super().__init__(WorkerCode.OUTCOME_UNKNOWN if cause is None else cause.code)
        self.args = (self.outcome,)


class CancelledAfterCommit(asyncio.CancelledError):
    """The caller cancelled a worker CALL that may already have committed."""

    def __init__(self, cancellation: asyncio.CancelledError) -> None:
        self.cancellation = cancellation
        super().__init__(*cancellation.args)
