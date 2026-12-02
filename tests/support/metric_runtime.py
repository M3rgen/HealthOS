"""Build a plugin host and synthetic release/measurements for metric binding tests."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

from derived_records import store, summary

from app.core.config import Settings
from app.core.plugin_health_contract import CivilWindow
from app.plugin_runtime import build_plugin_host
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_restart import ManagedSupervisor
from support.plugin_lifecycle_worker import with_test_dispatch

OWNER = "example.metric-fixture"
KEY = "2f" * 32
METRIC = "pulse-index"
DAY = date(2004, 3, 19)
WINDOW = CivilWindow(DAY.isoformat(), "2004-03-20", "UTC")
ALT_WINDOW = CivilWindow("2004-03-18", "2004-03-19", "UTC")
REFERENCE = 27.125
LATE = 28.375
LEGACY_SENTINEL = "fixture-sentinel-not-for-output"
RESTING = "daily-resting-heart-rate"
UNIT = "points"
METHOD = "fixture/1"


def make_host(sessions, path, *, safe=False):
    settings = Settings(
        _env_file=None,
        app_env="test",
        healthos_sources="none",
        healthos_plugin_registry="off",
        healthos_plugin_state_dir=path / "state",
        healthos_plugin_secrets_dir=path / "secret-home",
        healthos_plugin_code_dir=path / "code",
    )
    return build_plugin_host(settings, sessions, safe_mode=safe, supervisor=ManagedSupervisor(None))


def record(kinds, *, declaration="read", key=KEY, version="0.1.0", owner=OWNER):
    manifest = json.loads(Path("docs/plugins/examples/manifest.json").read_text())
    manifest["id"] = owner
    manifest["version"] = version
    manifest["extensions"] = kinds
    manifest["permissions"]["health_data"] = declaration
    manifest.pop("frontend", None)
    generation = int(version.rpartition(".")[2]) + 1
    return RecordedPlugin(owner, version, f"{generation:064x}", "e" * 64, manifest, generation, key)


def register(host, callback, *, configure=None, extensions=(), **options):
    release = record(["metrics", *extensions], **options)
    pending = host.contexts.builder(release, {})
    pending.context.metrics.add(METRIC, callback, unit=UNIT, method_version=METHOD)
    if configure is not None:
        configure(pending.context)
    published = with_test_dispatch(pending.seal())
    host.registry.publish(published)
    # Effectively publish a verified release without scripting a migration helper in these tests.
    host.runtime.ready = None
    return published


async def record_measurement(sessions, value=REFERENCE, *, key="fixture-first"):
    await store(sessions, RESTING, summary(RESTING, key, DAY, beatsPerMinute=value))


async def compute(call, _window):
    page = await call.health.daily("resting_bpm", window=WINDOW)
    return call.metrics.result(
        value=page.rows[0].value,
        inputs=(page.ref,),
        parameters={},
        missing_reason=page.rows[0].missing_reason and "unavailable",
    )


def legacy(value, evidence=(LEGACY_SENTINEL,)):
    return {
        "value": value,
        "unit": UNIT,
        "method_version": METHOD,
        "evidence": evidence,
        "missing_reason": LEGACY_SENTINEL if value is None else None,
        "uncertainty": LEGACY_SENTINEL,
    }


async def refresh(host, owner=OWNER):
    async with host.runtime.admit(owner):
        assert await host.contexts.job(owner).metrics.refresh(METRIC, window=WINDOW) is None


async def history(host, owner=OWNER, **options):
    async with host.runtime.admit(owner):
        return await host.contexts.job(owner).metrics.history(METRIC, **options)


def at(hour):
    return datetime(DAY.year, DAY.month, DAY.day, hour, tzinfo=UTC)
