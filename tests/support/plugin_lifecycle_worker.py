"""Real lifecycle worker helpers with synthetic process notifications."""

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace

from app.core.plugin_dispatch_port import InProcessDispatch, dispatch_for
from app.plugin_dispatch_adapters import worker_dispatch
from app.services.operations.plugin_worker_loader import ApprovedRelease, WorkerLoader


def worker_loader(root, uid, version, **kwargs):
    return WorkerLoader(root, uid, version, dispatch_factory=worker_dispatch, **kwargs)


def start_worker(loader, record, builder, registry):
    return loader.start(record, builder, registry, approved=ApprovedRelease.from_record(record))


async def worker_route(worker, descriptor=None, **ports):
    published = worker.registrations
    descriptor = published.descriptors[0] if descriptor is None else descriptor
    call = SimpleNamespace(
        plugin_id=published.plugin_id,
        settings={},
        path={},
        query={},
        headers={},
        json=None,
        **ports,
    )
    async with dispatch_for(published).route(
        descriptor.registration.callback, call, deadline=asyncio.get_running_loop().time() + 5
    ) as response:
        return response


class WorkerSignal:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        os.mkfifo(self.path, 0o600)
        self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    async def read(self):
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        loop.add_reader(self.fd, ready.set)
        try:
            await asyncio.wait_for(ready.wait(), 10)
            return os.read(self.fd, 4096)
        finally:
            loop.remove_reader(self.fd)


def with_test_dispatch(registration):
    return replace(registration, dispatch=InProcessDispatch())
