"""Run the same daily validity vectors against the migrated PostgreSQL schema."""

import asyncio
from decimal import InvalidOperation, localcontext

import pytest
import sqlalchemy as sa
from alembic import command
from derived_records import DAY
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from support.daily_method_cutover import (
    NEW_METHODS,
    OLD_METHODS,
    apple_versions,
    cache_revisions,
    check_awake_only_group_widening,
    check_daily_migration,
    check_generation_isolation,
    check_sleep_widening_scope,
    fresh_document,
    seed_generations,
)
from support.daily_operand_matrix import (
    check_exact_operand_path_matrix,
    check_resting_bounds_matrix,
    check_step_bounds_matrix,
    matrix_forms,
)
from support.daily_validity_garmin import (
    OVERSIZED_PUBLICATIONS,
    RESTING_BINDINGS,
    RESTING_CHOICES,
    RESTING_TOKENS,
    SLEEP_BINDINGS,
    check_garmin_invalid_map_recovery,
    check_garmin_overflow_keeps_primary,
    check_garmin_oversized_api,
    check_garmin_oversized_heart,
    check_garmin_oversized_publication,
    check_garmin_publication_expires_warm_day,
    check_garmin_resting_binding,
    check_garmin_resting_choice,
    check_garmin_resting_legacy_reversion,
    check_garmin_resting_token,
    check_garmin_sleep_binding,
)
from support.daily_validity_google import (
    GOOGLE_SCALARS,
    GOOGLE_STEPS,
    STEP_EXPONENTS,
    check_google_oversized_date_component,
    check_google_oversized_platform,
    check_google_step_exponent,
    check_google_steps,
    check_google_summary,
    check_google_summary_exact_token,
    check_google_summary_identity,
)
from support.daily_validity_hae import (
    HAE_CHOICES,
    HAE_EXACT_SHIFTS,
    HAE_OVERFLOW_CASES,
    check_hae_choice,
    check_hae_overflow,
    check_hae_oversized_predecessor,
    check_hae_projection_flags,
)
from support.daily_validity_sleep import (
    ADMISSIONS,
    EXACT_CASES,
    ORDER_CASES,
    TAILS,
    check_admission,
    check_apple_tail,
    check_exact,
    check_gap,
    check_order,
)
from support.daily_validity_vectors import (
    GARMIN_BOUND_STEP_ZEROS,
    GARMIN_HRV_ROOT_SPELLINGS,
    GARMIN_SCALAR_BINDINGS,
    GARMIN_SCALAR_IDENTITIES,
    GARMIN_STEP_PUBLICATIONS,
    GARMIN_STEP_TOKENS,
    check_apple_heart_nonfinite_bounds,
    check_apple_negative,
    check_garmin_bound_step_zero,
    check_garmin_hrv_root_spellings,
    check_garmin_scalar_binding,
    check_garmin_scalar_identity,
    check_garmin_scalar_publication,
    check_garmin_step_publication,
    check_garmin_step_underflow,
    check_metric_domain,
    check_shared_controls,
    check_zero_scalar,
    garmin_scalar_publications,
)
from support.g_method_partition import check_retained_method_partition
from support.migration_chain import DAILY_VALIDITY, PLUGIN_NO_REPLACE
from test_pg_selected_input_invalidation import _until_fence_waiter

from app.models.derived import DerivedDay
from app.services.interpretation import derived

pytestmark = pytest.mark.integration


async def test_pg_metric_domain_json_and_numeric(pg_sessions):
    await check_shared_controls(pg_sessions)
    await check_metric_domain(pg_sessions)


async def test_pg_apple_signed_steps_and_same_instant(pg_sessions):
    await check_apple_negative(pg_sessions)


async def test_pg_zero_scalar_all_providers_and_bounds(pg_sessions):
    await check_zero_scalar(pg_sessions)


@pytest.mark.parametrize("metric", ["hrv_ms", "spo2"])
@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize("token,stored,expected", GARMIN_SCALAR_BINDINGS)
async def test_pg_garmin_scalar_requires_eligible_bound_and_stored_values(
    pg_sessions, metric, projected, token, stored, expected
):
    await check_garmin_scalar_binding(pg_sessions, metric, projected, token, stored, expected)


@pytest.mark.parametrize(
    "metric,state,root,body,expected",
    [
        pytest.param(metric, state, root, body, expected, id=f"{metric}-{state}-{root}")
        for metric, state, root, body, expected in garmin_scalar_publications()
    ],
)
async def test_pg_garmin_scalar_publication_inputs(
    pg_sessions, metric, state, root, body, expected
):
    await check_garmin_scalar_publication(pg_sessions, metric, state, body, expected)


@pytest.mark.parametrize("metric,identity,expected", GARMIN_SCALAR_IDENTITIES)
@pytest.mark.parametrize("pending", [False, True])
async def test_pg_garmin_scalar_publication_identity(
    pg_sessions, metric, identity, pending, expected
):
    await check_garmin_scalar_identity(pg_sessions, metric, identity, pending, expected)


@pytest.mark.parametrize("compact,spaced", GARMIN_HRV_ROOT_SPELLINGS)
async def test_pg_garmin_hrv_root_whitespace_keeps_alternate(pg_sessions, compact, spaced):
    await check_garmin_hrv_root_spellings(pg_sessions, compact, spaced)


@pytest.mark.parametrize("has_valid", [False, True])
async def test_pg_apple_heart_bounds_exclude_numeric_nan(pg_sessions, has_valid):
    await check_apple_heart_nonfinite_bounds(pg_sessions, has_valid, postgres=True)


@pytest.mark.parametrize("token,expected", GARMIN_STEP_TOKENS)
async def test_pg_garmin_step_bounds_exclude_nonzero_underflow(pg_sessions, token, expected):
    await check_garmin_step_underflow(pg_sessions, token, expected)


@pytest.mark.parametrize("body,expected", GARMIN_BOUND_STEP_ZEROS)
async def test_pg_garmin_step_zero_requires_usable_bound_source(pg_sessions, body, expected):
    await check_garmin_bound_step_zero(pg_sessions, body, expected)


@pytest.mark.parametrize("identity,pending,expected", GARMIN_STEP_PUBLICATIONS)
async def test_pg_garmin_step_publication_identity(pg_sessions, identity, pending, expected):
    await check_garmin_step_publication(pg_sessions, identity, pending, expected)


@pytest.mark.parametrize("vector", GOOGLE_SCALARS)
@pytest.mark.parametrize("identity", ["distinct", "correction"])
async def test_pg_google_projected_full_and_packet_agree(
    pg_sessions, monkeypatch, vector, identity
):
    await check_google_summary(pg_sessions, monkeypatch, vector, identity)


@pytest.mark.parametrize("identity", ["resighted", "deleted", "superseded", "quarantined"])
async def test_pg_google_summary_identity(pg_sessions, monkeypatch, identity):
    await check_google_summary_identity(pg_sessions, monkeypatch, identity)


@pytest.mark.parametrize("fields,expected", GOOGLE_STEPS)
async def test_pg_google_step_packet_aliases(pg_sessions, fields, expected):
    await check_google_steps(pg_sessions, fields, expected, packets=True)


@pytest.mark.parametrize("count,expected", STEP_EXPONENTS)
@pytest.mark.parametrize("correction", [False, True])
async def test_pg_google_step_exponent(pg_sessions, count, expected, correction):
    await check_google_step_exponent(pg_sessions, count, expected, correction=correction)


async def test_pg_google_step_exact_numeric_token(pg_sessions):
    await check_google_steps(pg_sessions, {"countSum": 9}, 9, packets=True, exact=True)


@pytest.mark.parametrize("spelling", ["-1e-10000", "1e-10000"])
async def test_pg_google_summary_exact_numeric_token(pg_sessions, spelling):
    await check_google_summary_exact_token(pg_sessions, spelling)


@pytest.mark.parametrize("primary,backup,expected,api_expected", RESTING_CHOICES)
async def test_pg_garmin_resting_field_selection(
    pg_sessions, primary, backup, expected, api_expected
):
    await check_garmin_resting_choice(pg_sessions, primary, backup, expected, api_expected)


@pytest.mark.parametrize("spelling,expected,winner", RESTING_TOKENS)
async def test_pg_garmin_resting_exact_number(pg_sessions, spelling, expected, winner):
    await check_garmin_resting_token(pg_sessions, spelling, expected, winner)


@pytest.mark.parametrize("binding,expected", RESTING_BINDINGS)
@pytest.mark.parametrize("stored", [-2, 0, 51])
async def test_pg_garmin_bound_backup_pending_and_legacy(pg_sessions, binding, stored, expected):
    await check_garmin_resting_binding(pg_sessions, binding, stored, expected)


@pytest.mark.parametrize("change", ["extra", "decimal", "boolean", "string"])
async def test_pg_garmin_publication_expires_warm_day(pg_sessions, change):
    await check_garmin_publication_expires_warm_day(pg_sessions, change)


@pytest.mark.parametrize("change", ["extra", "string"])
async def test_pg_garmin_publication_expires_for_a_dmy_writer(pg_sessions, database_url, change):
    """The day key is ISO whatever DateStyle the writing session uses."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.engine import ASYNCPG_SERVER_SETTINGS

    engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"DateStyle": "SQL, DMY", **ASYNCPG_SERVER_SETTINGS}},
    )
    try:
        writers = async_sessionmaker(engine, expire_on_commit=False)
        await check_garmin_publication_expires_warm_day(pg_sessions, change, writers=writers)
    finally:
        await engine.dispose()


async def test_pg_garmin_resting_legacy_reversion(pg_sessions):
    await check_garmin_resting_legacy_reversion(pg_sessions)


@pytest.mark.parametrize("vector", HAE_CHOICES)
async def test_pg_hae_quantity_choice_and_projection_flags(pg_sessions, vector):
    await check_hae_choice(pg_sessions, vector)


async def test_pg_hae_quantity_revision_preserves_quarantine(pg_sessions):
    await check_hae_projection_flags(pg_sessions)


@pytest.mark.parametrize("vector", HAE_EXACT_SHIFTS)
async def test_pg_hae_exact_unit_shift(pg_sessions, vector):
    await check_hae_choice(pg_sessions, vector)


@pytest.mark.parametrize("case", HAE_OVERFLOW_CASES)
async def test_pg_hae_overflow_never_publishes_generic_quantity(pg_sessions, case):
    await check_hae_overflow(pg_sessions, case)


@pytest.mark.parametrize("vector", OVERSIZED_PUBLICATIONS)
@pytest.mark.parametrize("extra", [False, True])
async def test_pg_garmin_oversized_publication(pg_sessions, vector, extra):
    await check_garmin_oversized_publication(pg_sessions, vector, extra)


@pytest.mark.parametrize(
    "index,form,published",
    [
        pytest.param(i, form, published, id=name)
        for i, form, published, name in matrix_forms(postgres=True)
    ],
)
@pytest.mark.parametrize("trap", [True, False])
async def test_pg_exact_operand_path_matrix(pg_sessions, index, form, published, trap):
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        await check_exact_operand_path_matrix(pg_sessions, index, form, published)
        assert not any(context.flags.values())


@pytest.mark.parametrize("path", ["second-window", "unordered", "packed-tail"])
async def test_pg_exact_operand_path_matrix_steps_bounds(pg_sessions, monkeypatch, path):
    await check_step_bounds_matrix(pg_sessions, monkeypatch, path)


async def test_pg_exact_operand_path_matrix_resting_bounds(pg_sessions):
    await check_resting_bounds_matrix(pg_sessions)


async def test_pg_google_oversized_date_component(pg_sessions):
    await check_google_oversized_date_component(pg_sessions, "1" + "0" * 400)


async def test_pg_google_summary_oversized_platform(pg_sessions):
    await check_google_oversized_platform(pg_sessions)


@pytest.mark.parametrize("path", ["index", "adjacent"])
async def test_pg_garmin_time_ignores_oversized_resting_leaf(pg_sessions, path):
    await check_garmin_oversized_heart(pg_sessions, path)


async def test_pg_garmin_raw_summary_oversized_numeric_operand(pg_sessions):
    await check_garmin_oversized_api(pg_sessions)


async def test_pg_hae_archive_oversized_predecessor(pg_sessions):
    await check_hae_oversized_predecessor(pg_sessions)


@pytest.mark.parametrize(
    "extra",
    ["9" * 4301, '"9"', "1.0", "true", "[]", "9223372036854775808"],
    ids=["oversized", "string", "fraction", "boolean", "container", "bigint"],
)
async def test_pg_garmin_out_of_window_invalid_map_recovery(pg_sessions, extra):
    await check_garmin_invalid_map_recovery(pg_sessions, extra)


@pytest.mark.parametrize("primary,stored", [(0, "0"), (-2, "-2"), (0.0004, "0")])
@pytest.mark.parametrize("backup", ["1e300", "1e400"])
async def test_pg_garmin_backup_overflow_keeps_finite_primary(pg_sessions, primary, backup, stored):
    await check_garmin_overflow_keeps_primary(pg_sessions, primary, backup, stored)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("vector", TAILS)
async def test_pg_apple_tail_threshold_and_precision(pg_sessions, vector, reverse):
    await check_apple_tail(pg_sessions, vector, reverse, False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", EXACT_CASES)
async def test_pg_sleep_exact_rank_and_overlap(pg_sessions, kind, reverse):
    await check_exact(pg_sessions, kind, reverse, False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", ORDER_CASES)
async def test_pg_sleep_order_and_choice(pg_sessions, kind, reverse):
    await check_order(pg_sessions, kind, reverse, False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ADMISSIONS)
async def test_pg_sleep_admission_overlap_and_revision(pg_sessions, case, reverse):
    await check_admission(pg_sessions, case, reverse, False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap,expected", ((3599999999, [3]), (3600000000, [1, 2])))
async def test_pg_apple_sleep_splits_at_one_hour(pg_sessions, gap, expected, reverse):
    await check_gap(pg_sessions, gap, expected, reverse, False)


@pytest.mark.parametrize("binding", SLEEP_BINDINGS)
async def test_pg_garmin_sleep_publication_identity(pg_sessions, binding):
    await check_garmin_sleep_binding(pg_sessions, binding)


@pytest.mark.parametrize("site", [12, 13, 19])
@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_daily_scalar_order_and_exact_means(
    pg_sessions, monkeypatch, clock, site, reverse
):
    from support.daily_determinism import (
        check_apple_scalar_order_and_mean,
        check_google_summary_order,
    )

    if site == 19:
        await check_google_summary_order(pg_sessions, monkeypatch, clock, reverse)
    else:
        await check_apple_scalar_order_and_mean(pg_sessions, site, reverse)


@pytest.mark.parametrize("metric", ["steps", "resting_bpm", "hrv_ms", "spo2"])
@pytest.mark.parametrize("state", ["sole", "missing", "collision"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_daily_legacy_binding_collision(pg_sessions, metric, state, reverse):
    from support.daily_determinism import check_garmin_daily_binding

    await check_garmin_daily_binding(pg_sessions, metric, state, reverse)


@pytest.mark.parametrize("site", [15, 16, 17, 18])
@pytest.mark.parametrize("reverse", [False, True])
async def test_pg_daily_exact_step_shares_and_masks(pg_sessions, monkeypatch, reverse, site):
    from support.daily_determinism import check_apple_step_shares, check_google_step_shares

    if site == 15:
        await check_google_step_shares(pg_sessions, monkeypatch, reverse, postgres=True)
    else:
        await check_apple_step_shares(pg_sessions, monkeypatch, reverse, site)


def _daily_trigger_catalog(engine):
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), "
            "pg_get_functiondef(t.tgfoid), p.proname, p.prosrc, "
            "t.tgenabled, t.tgdeferrable, t.tginitdeferred "
            "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_proc p ON p.oid = t.tgfoid "
            "WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace "
            "ORDER BY c.relname, t.tgname"
        ).all()
    drain = next(row for row in rows if row.tgname == "derived_day_pending_drain")
    assert (drain.tgenabled, drain.tgdeferrable, drain.tginitdeferred) == ("A", True, True)
    return rows


def _check_daily_trigger_bodies(rows, *, head):
    from support.migration_chain import SELECTED_MIGRATION

    from app.models.derived_invalidation import GUARDS

    expected = GUARDS.functions if head else SELECTED_MIGRATION.PG_FUNCTIONS
    assert {
        row.proname: (row.prosrc, row.tgenabled) for row in rows if row.proname in expected
    } == {name: (body, "A") for name, body in expected.items()}


def test_pg_daily_0063_deferred_fence_and_reupgrade(database_url, alembic_config):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))

    try:
        check_daily_migration(
            alembic_config,
            engine,
            lambda: _daily_trigger_catalog(engine),
            _check_daily_trigger_bodies,
        )
    finally:
        engine.dispose()


def test_pg_daily_0063_expiry_survives_impossible_counters(database_url, alembic_config):
    from support.daily_method_cutover import check_impossible_counters

    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        check_impossible_counters(alembic_config, engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("forward", [True, False], ids=["upgrade", "downgrade"])
def test_pg_daily_0063_refuses_locked_returning_day(
    database_url, alembic_config, monkeypatch, forward
):
    start, target = (
        (PLUGIN_NO_REPLACE, DAILY_VALIDITY) if forward else (DAILY_VALIDITY, PLUGIN_NO_REPLACE)
    )
    operation = command.upgrade if forward else command.downgrade
    method = (NEW_METHODS if forward else OLD_METHODS)[0]
    command.upgrade(alembic_config, start)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    engine_from_config = sa.engine_from_config

    def bounded_engine(*args, connect_args, **kwargs):
        connect_args["options"] += " -cstatement_timeout=2000"
        return engine_from_config(*args, connect_args=connect_args, **kwargs)

    monkeypatch.setattr(sa, "engine_from_config", bounded_engine)
    try:
        with engine.begin() as writer:
            seed_generations(writer)
        before = _daily_trigger_catalog(engine), cache_revisions(engine)
        with engine.begin() as holder:
            assert (
                holder.execute(
                    text("SELECT method FROM derived_days WHERE method = :method FOR UPDATE"),
                    {"method": method},
                ).scalar_one()
                == method
            )
            with pytest.raises(DBAPIError) as refused:
                operation(alembic_config, target)
            assert refused.value.orig.sqlstate == "55P03"
        with engine.connect() as reader:
            assert reader.scalar(text("SELECT version_num FROM alembic_version")) == start
        assert (_daily_trigger_catalog(engine), cache_revisions(engine)) == before
    finally:
        engine.dispose()


_STATE = """
SELECT 'function', p.proname::text, md5(p.prosrc) FROM pg_proc p
  WHERE p.pronamespace = 'public'::regnamespace
UNION ALL SELECT 'relation', c.relname::text, c.relkind::text FROM pg_class c
  WHERE c.relnamespace = 'public'::regnamespace
UNION ALL SELECT 'pending', count(*)::text, '' FROM derived_day_pending
ORDER BY 1, 2, 3
"""


@pytest.mark.parametrize("forward", [True, False], ids=["upgrade", "downgrade"])
def test_pg_daily_0063_refuses_a_held_stamp_row(database_url, alembic_config, monkeypatch, forward):
    """A locking read of the Alembic stamp makes 0063 refuse before its first change, both
    ways, instead of waiting at the final revision bump while writers are excluded."""
    start, target = (
        (PLUGIN_NO_REPLACE, DAILY_VALIDITY) if forward else (DAILY_VALIDITY, PLUGIN_NO_REPLACE)
    )
    operation = command.upgrade if forward else command.downgrade
    command.upgrade(alembic_config, start)
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    engine_from_config = sa.engine_from_config

    def bounded_engine(*args, connect_args, **kwargs):
        connect_args["options"] += " -cstatement_timeout=2000"
        return engine_from_config(*args, connect_args=connect_args, **kwargs)

    monkeypatch.setattr(sa, "engine_from_config", bounded_engine)

    def state():
        with engine.connect() as reader:
            objects = [tuple(row) for row in reader.execute(text(_STATE))]
        return _daily_trigger_catalog(engine), cache_revisions(engine), objects

    try:
        with engine.begin() as writer:
            seed_generations(writer)
        before = state()
        with engine.begin() as holder:
            held = holder.execute(text("SELECT version_num FROM alembic_version FOR UPDATE"))
            assert held.scalar_one() == start
            with pytest.raises(DBAPIError) as refused:
                operation(alembic_config, target)
            assert refused.value.orig.sqlstate == "55P03"
            assert "alembic_version" in refused.value.statement
        with engine.connect() as reader:
            assert reader.scalar(text("SELECT version_num FROM alembic_version")) == start
        assert state() == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("stage", [False, True])
async def test_pg_daily_method_generation_isolation(pg_sessions, stage):
    cache, apple = await check_generation_isolation(pg_sessions, stage)
    before = await cache.state(pg_sessions)
    context = cache.contexts[0]
    target = DAY, f"source-daily/15:{context.selection_key}"
    revision = before[target][0] + 1
    queued, release = asyncio.Event(), asyncio.Event()

    async def write():
        async with pg_sessions.begin() as writer:
            await writer.execute(text("SET LOCAL statement_timeout = '8s'"))
            writer.add(apple.version(3))
            await writer.flush()
            assert await writer.scalar(
                text(
                    "SELECT count(*) FROM derived_day_pending "
                    "WHERE xact = pg_current_xact_id()::text::bigint"
                )
            ) == len(cache.contexts)
            queued.set()
            await release.wait()

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        async with pg_sessions.begin() as builder:
            assert await derived.build_fence(builder)
            row = await builder.get(DerivedDay, (DAY, "UTC", target[1]))
            assert row is not None
            row.revision = revision
            await builder.flush()
            builds = row.build_count
            writer = tasks.create_task(write())
            await _until_fence_waiter(pg_sessions, writer)
            result = await derived.rebuild_day(builder, DAY, "UTC", context=context)
            await builder.refresh(row)
            assert result["state"] == "current" and row.build_count == builds + 1
        await queued.wait()
        current = before | {target: (revision, revision)}
        assert await cache.state(pg_sessions) == current
        release.set()
    async with pg_sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM derived_day_pending")) == 0
    await cache.assert_expired(pg_sessions, current)
    document = await fresh_document(pg_sessions, context, DAY)
    if stage:
        assert document["selected"]["sleep_seconds"]["value"] == 174600
    else:
        assert [
            identifier
            for table, identifier, _, scopes in document["_scoped_input_members"]
            if table == "apple_raw_records" and "apple.steps" in scopes
        ] == [(await apple_versions(pg_sessions, apple))[-1]]


@pytest.mark.parametrize("case", ["normalized-quarantine", "night-version", "valid-tail"])
async def test_pg_sleep_widening_scope(pg_sessions, case):
    await check_sleep_widening_scope(pg_sessions, case)


@pytest.mark.parametrize("write", ["quarantine", "equal-end-correction"])
async def test_pg_awake_only_group_widening(pg_sessions, write):
    await check_awake_only_group_widening(pg_sessions, write)


async def test_pg_daily_retained_method_partition(pg_sessions, monkeypatch, tmp_path):
    await check_retained_method_partition(pg_sessions, monkeypatch, tmp_path)
