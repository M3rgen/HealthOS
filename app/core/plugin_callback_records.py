"""Replay pages keep the archive owner's byte budget and record order."""

from collections.abc import AsyncIterator, Sequence
from typing import cast

from app.core.plugin_byte_stream import ByteReader, StreamFailure
from app.core.plugin_callback_values import CALL_VALUE_LIMIT
from app.core.plugin_sdk_transfer import Pull, decode_value, encode_value
from app.core.plugin_sdk_values import archived_in, plain
from app.core.plugin_types import ArchivedRecord
from app.core.plugin_wire import Json, ReplyCode
from app.core.plugin_wire_values import WireError

REPLAY_PAGE_RECORDS = 5000


def record_page(value: Json) -> bool:
    return isinstance(value, dict) and value.get("encoding") == "records"


async def record_chunks(records: Sequence[ArchivedRecord], limit: int) -> AsyncIterator[bytes]:
    if len(records) > REPLAY_PAGE_RECORDS:
        raise StreamFailure(ReplyCode.SDK_PAYLOAD_BUDGET)
    for record in records:
        try:
            encoded = encode_value(plain(record), limit - 2)
        except WireError:
            raise StreamFailure(ReplyCode.SDK_PAYLOAD_BUDGET) from None
        # Replay already accounts for the larger legacy charge. Preserve its serialized floor.
        limit -= len(encoded) + 2
        yield encoded + b"\n"


async def pull_records(descriptor: Json, pull: Pull) -> list[ArchivedRecord]:
    if not record_page(descriptor):
        raise WireError()
    data = cast(dict[str, Json], descriptor)
    reader = ByteReader({**data, "encoding": "bytes"}, CALL_VALUE_LIMIT, pull)
    remaining = reader.limit
    page: list[ArchivedRecord] = []
    record = bytearray()
    async for chunk in reader:
        remaining -= len(chunk)
        record.extend(chunk)
        if chunk.endswith(b"\n"):
            remaining -= 1
            if len(page) >= REPLAY_PAGE_RECORDS or remaining < 0:
                raise StreamFailure(ReplyCode.SDK_PAYLOAD_BUDGET)
            record.pop()
            page.append(archived_in(decode_value(record)))
            record.clear()
    if record:
        raise WireError()
    return page
