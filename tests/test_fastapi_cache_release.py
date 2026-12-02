"""A test's FastAPI dependency override must not keep its engine alive for the rest of the run.

FastAPI caches callable classification on the callable itself (fastapi.dependencies.models).
Tests that override get_session with a per-test closure leaked that test's engine and its
SQLAlchemy compiled cache, and one xdist worker of the unit suite grew past 2.5 GB.
"""

import ast
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

FIXTURES = ("_fastapi_call_caches", "released_fastapi_dependencies")

PROBE = """
import gc
import weakref

import httpx
from fastapi import Depends, FastAPI


class Engine:
    pass


held = []


def dependency():
    return None


async def test_request_with_an_override_closure():
    engine = Engine()
    held.append(weakref.ref(engine))
    application = FastAPI()

    @application.get("/")
    async def read(value=Depends(dependency)):
        return {"overridden": value is not None}

    async def override():
        return engine

    application.dependency_overrides[dependency] = override
    transport = httpx.ASGITransport(application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/")).json() == {"overridden": True}


def test_the_engine_was_collected():
    gc.collect()
    assert held[0]() is None
"""


@pytest.mark.parametrize("released", [True, False], ids=["with-fixture", "without-fixture"])
def test_override_closures_are_released_after_each_test(pytester, released):
    source = Path(__file__).with_name("conftest.py").read_text()
    fixtures = [
        ast.unparse(node)
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name in FIXTURES
    ]
    assert len(fixtures) == len(FIXTURES)
    header = "import pytest\nfrom collections.abc import Iterator\n"
    pytester.makeconftest(header + ("\n\n".join(fixtures) if released else ""))
    pytester.makeini("[pytest]\nasyncio_mode = auto\n")
    pytester.makepyfile(PROBE)
    result = pytester.runpytest_subprocess("-q", "-p", "no:xdist", "-p", "no:randomly")
    # Without the fixture FastAPI still holds the closure: the probe can see the leak.
    result.assert_outcomes(passed=2 if released else 1, failed=0 if released else 1)
