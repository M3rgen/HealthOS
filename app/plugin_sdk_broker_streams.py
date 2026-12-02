"""Streaming SDK ports with the original input lease and operation owner."""

import asyncio
from typing import Any

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import IMPORT_LIMIT, ByteReader, StreamFailure
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_sdk_transfer import Pull
from app.plugin_dispatch_streams import CallbackExchange
from app.services.providers.plugin_imports import FileOperation


async def archive_stream(
    archive: sdk.Archive | None, operation: sdk.Operation | None, args: dict[str, Any], pull: Pull
) -> sdk.PayloadReceipt:
    if (
        archive is None
        or not callable(getattr(archive, "append_stream", None))
        or operation is None
    ):
        raise SdkError("sdk_unavailable")
    stream = ByteReader(args["stream"], IMPORT_LIMIT, pull)
    try:
        try:
            return await archive.append_stream(
                stream, operation=operation, media_type=args["media_type"], channel=args["channel"]
            )
        finally:
            owner = asyncio.current_task()
            if owner is not None and not owner.cancelling():
                await stream.aclose()
    except StreamFailure as exc:
        raise SdkError(exc.code.value) from None


async def stream_operation(
    exchange: CallbackExchange | None,
    operation: sdk.Operation | None,
    op: Op,
    args: dict[str, Any],
    pull: Pull,
) -> Any:
    if op is Op.OPERATION_PARSE:
        if not isinstance(operation, FileOperation):
            raise SdkError("sdk_unavailable")
        lease = operation._lease
        operation.check_cancelled()
        return dict(
            max_uncompressed_bytes=lease.output_limit,
            max_input_bytes=lease.input_limit,
            idle_seconds=lease.host.idle_seconds,
            progress=lease.last_progress,
        )
    if exchange is None:
        raise SdkError("sdk_unavailable")
    try:
        return await exchange.handle(op, args, pull)
    except StreamFailure as exc:
        raise SdkError(exc.code.value) from None
