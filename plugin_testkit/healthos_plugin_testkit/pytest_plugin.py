"""Opt in from the project's conftest with pytest_plugins."""

import pytest
import pytest_asyncio

from app.services.operations import plugin_process

from .archive import SyntheticArchive
from .frontend import FrontendFixture
from .host import PluginHost
from .worker import PluginWorker

_BOOTSTRAP_WITH_STUB_SDK = """\
import sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
from app.plugin_worker import WorkerRuntime
from app.services.operations.plugin_process import WorkerIdentity, worker_main
identity = WorkerIdentity.from_arguments(sys.argv[4:])
runtime = WorkerRuntime(identity, lambda scope, context: SimpleNamespace())
worker_main(int(sys.argv[2]), identity, runtime)
"""


@pytest.fixture
def worker_stub_sdk(monkeypatch):
    """Supply an empty SDK stand-in only when running a fixture in a child process."""
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", _BOOTSTRAP_WITH_STUB_SDK)


@pytest_asyncio.fixture
async def plugin_host(tmp_path):
    host = PluginHost(tmp_path / "plugin-secrets")
    try:
        yield host
    finally:
        await host.stop()


@pytest_asyncio.fixture
async def plugin_worker(tmp_path, worker_stub_sdk):
    worker = PluginWorker(tmp_path / "plugin-worker")
    try:
        yield worker
    finally:
        await worker.close()


@pytest.fixture
def plugin_archive():
    return SyntheticArchive("example.synthetic")


@pytest.fixture
def plugin_http(plugin_host):
    return plugin_host.http


@pytest.fixture
def plugin_frontend():
    return FrontendFixture()
