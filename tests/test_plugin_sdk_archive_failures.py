"""Exercise a later physical checkout failure during a real worker import."""

from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_dispatch_ingress import MEDIA, OWNER, ingress_host
from support.plugin_dispatch_project import project
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_archive import seed_plugins
from test_plugin_dispatch_process import callback, context, dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.models.plugin_archive import PluginPayload
from app.services.archive.plugin_streams import StreamWriter
from app.services.providers.plugin_imports import PluginImports

SOURCE = """
from app.core.plugin_sdk_protocol import SdkError

async def ingest(call, body, operation):
    try:
        await call.archive.append_stream(body, operation=operation)
    except SdkError as error:
        assert str(error) == "sql_execution_failed"
        return dict(status="partial", records=0, new=0, rows=0, skipped=0, invalid=1)
    raise AssertionError("expected a checkout failure")

async def healthy(call):
    return {"alive": True}

def setup(ctx):
    ctx.imports.add("synthetic", ingest, max_upload_bytes=65536,
                    max_uncompressed_bytes=65536,
                    media_types=["application/octet-stream"])
    ctx.routes.add("GET", "/healthy", healthy)
"""


@asynccontextmanager
async def limited_pool(source):
    engine = create_async_engine(
        source.kw["bind"].url, pool_size=1, max_overflow=0, pool_timeout=0.05
    )
    try:
        yield engine, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_archive_stream_later_checkout_returns_fixed_error(
    archive_sessions, capacity, tmp_path, worker, monkeypatch
):
    await seed_plugins(archive_sessions, OWNER)
    await worker.load(project(tmp_path, SOURCE, extensions=("imports", "frontend", "routes")))
    raw = b"synthetic stream fragment"
    async with limited_pool(archive_sessions) as (engine, sessions):
        ingress = ingress_host(worker, sessions, capacity(), settings={})
        ingress.registry.publish(worker.loaded.registrations)
        finish = StreamWriter.finish

        async def finish_with_occupied_pool(self, session, error_code, tail=b""):
            if error_code is None:
                async with engine.connect():
                    # The stream's first SQL unit already checked out and returned a connection.
                    await session.connection()
            return await finish(self, session, error_code, tail)

        async def body():
            yield raw

        monkeypatch.setattr(StreamWriter, "finish", finish_with_occupied_pool)
        result = await PluginImports(ingress).upload(
            OWNER, "synthetic", [(b"content-type", MEDIA)], body()
        )
        assert result["status"] == "partial" and result["invalid"] == 1
        assert worker.loaded.process.returncode is None
        route = callback(worker.loaded.registrations, "routes")
        async with dispatcher(worker).route(route, context(), deadline=deadline()) as value:
            assert value == {"alive": True}
        async with sessions() as session:
            stored = (await session.scalars(select(PluginPayload))).one()
            assert not stored.complete and stored.body_size == len(raw)
            assert stored.error_code == "archive_stream_incomplete"
        assert engine.pool.checkedout() == 0 and ingress.runtime.in_use == 0
