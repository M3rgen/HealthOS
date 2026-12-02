"""Both blocked socket writers retain independent data and control credits."""

import asyncio
import socket

import pytest

from app.core.plugin_wire import QUEUE_SIZE, Frame, Kind, read_frame
from app.core.plugin_wire_values import MAX_CHUNK, encode_bytes
from app.services.operations.plugin_process_watch import WorkerCapacity, _Outbox

EPOCH = "0" * 32


async def test_both_directions_keep_eight_control_and_eight_data_frames():
    left, right = socket.socketpair()
    sockets = (left, right)
    for sock in sockets:
        sock.setblocking(False)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    queues = (_Outbox(), _Outbox())
    data = {"offset": 0, **encode_bytes(b"z" * MAX_CHUNK)}
    for side, queue in enumerate(queues):
        for count in range(QUEUE_SIZE):
            ident = 2 * count + side + 1
            queue.put(Frame(Kind.DATA, ident, None, EPOCH, data))
            queue.put(Frame(Kind.OK, ident, None, EPOCH, {"value": None}))
        with pytest.raises(WorkerCapacity):
            queue.put(Frame(Kind.DATA, 99, None, EPOCH, data))
        with pytest.raises(WorkerCapacity):
            queue.put(Frame(Kind.OK, 99, None, EPOCH, {"value": None}))

    writers = [
        asyncio.create_task(queue.write(sock)) for queue, sock in zip(queues, sockets, strict=True)
    ]
    try:
        async with asyncio.timeout(5):
            for _ in range(QUEUE_SIZE):
                for sock in sockets:
                    assert (await read_frame(sock)).kind is Kind.OK
            assert all(len(queue.data) == 8 for queue in queues)
            for _ in range(QUEUE_SIZE):
                for sock in sockets:
                    assert (await read_frame(sock)).kind is Kind.DATA
    finally:
        for task in writers:
            task.cancel()
        await asyncio.gather(*writers, return_exceptions=True)
        for sock in sockets:
            sock.close()
