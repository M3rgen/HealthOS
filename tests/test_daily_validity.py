"""Daily measurement eligibility and unaffected shared-reader controls."""

from datetime import timedelta
from decimal import Decimal, Inexact, InvalidOperation, localcontext

import pytest
from alembic.config import Config
from sqlalchemy import create_engine
from support.daily_method_cutover import (
    check_awake_only_group_widening,
    check_daily_migration,
    check_generation_isolation,
    check_sleep_widening_scope,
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
from support.pg_backend import BACKEND

from app.core.config import get_settings
from app.core.daily_operands import OperandIssue, exact_operand


async def test_metric_domain_and_shared_controls(sessions):
    await check_shared_controls(sessions)
    await check_metric_domain(sessions)


async def test_apple_negative_never_masks_or_reserves(sessions):
    await check_apple_negative(sessions)


async def test_zero_scalar_cannot_win_or_appear_as_rival(sessions):
    await check_zero_scalar(sessions)


@pytest.mark.parametrize("metric", ["hrv_ms", "spo2"])
@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize("token,stored,expected", GARMIN_SCALAR_BINDINGS)
async def test_garmin_scalar_requires_eligible_bound_and_stored_values(
    sessions, metric, projected, token, stored, expected
):
    await check_garmin_scalar_binding(sessions, metric, projected, token, stored, expected)


@pytest.mark.parametrize(
    "metric,state,root,body,expected",
    [
        pytest.param(metric, state, root, body, expected, id=f"{metric}-{state}-{root}")
        for metric, state, root, body, expected in garmin_scalar_publications()
    ],
)
async def test_garmin_scalar_publication_inputs(sessions, metric, state, root, body, expected):
    await check_garmin_scalar_publication(sessions, metric, state, body, expected)


@pytest.mark.parametrize("metric,identity,expected", GARMIN_SCALAR_IDENTITIES)
@pytest.mark.parametrize("pending", [False, True])
async def test_garmin_scalar_publication_identity(sessions, metric, identity, pending, expected):
    await check_garmin_scalar_identity(sessions, metric, identity, pending, expected)


@pytest.mark.parametrize("compact,spaced", GARMIN_HRV_ROOT_SPELLINGS)
async def test_garmin_hrv_root_whitespace_keeps_alternate(sessions, compact, spaced):
    await check_garmin_hrv_root_spellings(sessions, compact, spaced)


@pytest.mark.parametrize("has_valid", [False, True])
async def test_apple_heart_bounds_exclude_nonfinite_rows(sessions, has_valid):
    await check_apple_heart_nonfinite_bounds(sessions, has_valid)


@pytest.mark.parametrize("token,expected", GARMIN_STEP_TOKENS)
async def test_garmin_step_bounds_exclude_nonzero_underflow(sessions, token, expected):
    await check_garmin_step_underflow(sessions, token, expected)


@pytest.mark.parametrize("body,expected", GARMIN_BOUND_STEP_ZEROS)
async def test_garmin_step_zero_requires_usable_bound_source(sessions, body, expected):
    await check_garmin_bound_step_zero(sessions, body, expected)


@pytest.mark.parametrize("identity,pending,expected", GARMIN_STEP_PUBLICATIONS)
async def test_garmin_step_publication_identity(sessions, identity, pending, expected):
    await check_garmin_step_publication(sessions, identity, pending, expected)


@pytest.mark.parametrize("vector", GOOGLE_SCALARS)
@pytest.mark.parametrize("identity", ["distinct", "correction"])
async def test_google_last_eligible_point_and_alias(sessions, monkeypatch, vector, identity):
    await check_google_summary(sessions, monkeypatch, vector, identity)


@pytest.mark.parametrize("identity", ["resighted", "deleted", "superseded", "quarantined"])
async def test_google_last_eligible_point_obeys_identity(sessions, monkeypatch, identity):
    await check_google_summary_identity(sessions, monkeypatch, identity)


@pytest.mark.parametrize("fields,expected", GOOGLE_STEPS)
async def test_google_step_aliases(sessions, fields, expected):
    await check_google_steps(sessions, fields, expected)


@pytest.mark.parametrize("count,expected", STEP_EXPONENTS)
@pytest.mark.parametrize("correction", [False, True])
async def test_google_step_exponent(sessions, count, expected, correction):
    await check_google_step_exponent(sessions, count, expected, correction=correction)


@pytest.mark.parametrize(
    "spelling, expected",
    [
        ("12", Decimal(12)),
        ("+０١.२_٣E+𐒠٢", Decimal(123)),
        ("sNaN٨", OperandIssue.NONFINITE),
        ("+INFINITY", OperandIssue.NONFINITE),
        ("Inf٨", OperandIssue.UNREADABLE),
        ("²", OperandIssue.UNREADABLE),
        ("Ⅷ", OperandIssue.UNREADABLE),
        ("1e²", OperandIssue.UNREADABLE),
    ],
)
def test_daily_operand_decimal_character_grammar(spelling, expected):
    assert exact_operand(spelling) == expected


def test_daily_operand_spelling_cap_includes_padding():
    assert exact_operand(" " * 19999 + "١") == Decimal(1)
    assert exact_operand(" " * 20000 + "١") is OperandIssue.TOO_LONG


@pytest.mark.parametrize(
    "count, expected",
    [
        ("İnf", 9),
        ("ıNF", 9),
        ("ſNaN", 9),
        pytest.param("0" * 4097, 0, id="ascii-zero-control"),
        pytest.param("٠" * 4097, 0, id="arabic-indic-zero"),
        pytest.param("-" + "٠" * 4097, 0, id="arabic-indic-signed-zero"),
        pytest.param("٠" * 4096 + "٨", 8, id="arabic-indic-eight"),
    ],
)
async def test_google_step_decimal_character_grammar(sessions, count, expected):
    await check_google_step_exponent(sessions, count, expected, correction=True)


async def test_google_step_exact_numeric_token(sessions):
    await check_google_steps(sessions, {"countSum": 9}, 9, exact=True)


@pytest.mark.parametrize("spelling", ["-1e-10000", "1e-10000"])
async def test_google_summary_exact_numeric_token(sessions, spelling):
    await check_google_summary_exact_token(sessions, spelling)


@pytest.mark.parametrize("primary,backup,expected,api_expected", RESTING_CHOICES)
async def test_garmin_backup_value_and_origin(sessions, primary, backup, expected, api_expected):
    await check_garmin_resting_choice(sessions, primary, backup, expected, api_expected)


@pytest.mark.parametrize("spelling,expected,winner", RESTING_TOKENS)
async def test_garmin_resting_exact_number(sessions, spelling, expected, winner):
    await check_garmin_resting_token(sessions, spelling, expected, winner)


@pytest.mark.parametrize("binding,expected", RESTING_BINDINGS)
@pytest.mark.parametrize("stored", [-2, 0, 51])
async def test_garmin_resting_binding(sessions, binding, stored, expected):
    await check_garmin_resting_binding(sessions, binding, stored, expected)


@pytest.mark.parametrize("change", ["extra", "decimal", "boolean", "string"])
async def test_garmin_publication_expires_warm_day(sessions, change):
    await check_garmin_publication_expires_warm_day(sessions, change)


async def test_garmin_resting_legacy_reversion(sessions):
    await check_garmin_resting_legacy_reversion(sessions)


@pytest.mark.parametrize("vector", HAE_CHOICES)
async def test_hae_avg_falls_through_per_metric(sessions, vector):
    await check_hae_choice(sessions, vector)


async def test_hae_quantity_revision_preserves_quarantine(sessions):
    await check_hae_projection_flags(sessions)


@pytest.mark.parametrize("vector", HAE_EXACT_SHIFTS)
async def test_hae_exact_unit_shift(sessions, vector):
    await check_hae_choice(sessions, vector)


@pytest.mark.parametrize("case", HAE_OVERFLOW_CASES)
async def test_hae_overflow_never_publishes_generic_quantity(sessions, case):
    await check_hae_overflow(sessions, case)


@pytest.mark.parametrize("vector", OVERSIZED_PUBLICATIONS)
@pytest.mark.parametrize("extra", [False, True])
async def test_garmin_oversized_publication(sessions, vector, extra):
    await check_garmin_oversized_publication(sessions, vector, extra)


@pytest.mark.parametrize(
    "index,form,published",
    [
        pytest.param(i, form, published, id=name)
        for i, form, published, name in matrix_forms(postgres=BACKEND == "postgres")
    ],
)
@pytest.mark.parametrize("trap", [True, False])
async def test_exact_operand_path_matrix(sessions, index, form, published, trap):
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        await check_exact_operand_path_matrix(sessions, index, form, published)
        assert not any(context.flags.values())


@pytest.mark.parametrize("path", ["second-window", "unordered", "packed-tail"])
async def test_exact_operand_path_matrix_steps_bounds(sessions, monkeypatch, path):
    await check_step_bounds_matrix(sessions, monkeypatch, path)


async def test_exact_operand_path_matrix_resting_bounds(sessions):
    await check_resting_bounds_matrix(sessions)


async def test_google_oversized_date_component(sessions):
    await check_google_oversized_date_component(sessions, "9" * 4301)


async def test_google_summary_oversized_platform(sessions):
    await check_google_oversized_platform(sessions)


@pytest.mark.parametrize("path", ["index", "adjacent"])
async def test_garmin_time_ignores_oversized_resting_leaf(sessions, path):
    await check_garmin_oversized_heart(sessions, path)


async def test_garmin_raw_summary_oversized_numeric_operand(sessions):
    await check_garmin_oversized_api(sessions)


async def test_hae_archive_oversized_predecessor(sessions):
    await check_hae_oversized_predecessor(sessions)


@pytest.mark.parametrize(
    "extra",
    ["9" * 4301, '"9"', "1.0", "true", "[]", "9223372036854775808"],
    ids=["oversized", "string", "fraction", "boolean", "container", "bigint"],
)
async def test_garmin_out_of_window_invalid_map_recovery(sessions, extra):
    await check_garmin_invalid_map_recovery(sessions, extra)


@pytest.mark.parametrize("primary,stored", [(0, "0"), (-2, "-2"), (0.0004, "0")])
@pytest.mark.parametrize("backup", ["1e300", "1e400"])
async def test_garmin_backup_overflow_keeps_finite_primary(sessions, primary, backup, stored):
    await check_garmin_overflow_keeps_primary(sessions, primary, backup, stored)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("vector", TAILS)
async def test_apple_tail_threshold_and_precision(sessions, vector, reverse, scan):
    await check_apple_tail(sessions, vector, reverse, scan)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("kind", EXACT_CASES)
async def test_sleep_exact_rank_and_overlap(sessions, kind, reverse, scan):
    await check_exact(sessions, kind, reverse, scan)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("kind", ORDER_CASES)
async def test_sleep_order_and_choice(sessions, kind, reverse, scan):
    await check_order(sessions, kind, reverse, scan)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("case", ADMISSIONS)
async def test_sleep_zero_span_zero_asleep_and_surviving_nap(sessions, case, reverse, scan):
    await check_admission(sessions, case, reverse, scan)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("gap,expected", ((3599999999, [3]), (3600000000, [1, 2])))
async def test_apple_sleep_splits_at_one_hour(sessions, gap, expected, reverse, scan):
    await check_gap(sessions, gap, expected, reverse, scan)


@pytest.mark.parametrize("trapped", [False, True])
async def test_sleep_decimal_traps(sessions, trapped):
    from support.daily_validity_sleep import (
        DAY,
        MIDNIGHT,
        STOP,
        ZONE,
        clock,
        ingest,
        night,
        records,
    )

    from app.models.health import SleepSession
    from app.services.interpretation.sleep_estimate import sleep_measure
    from app.services.providers import apple_sleep

    [record] = records(
        [night(clock("01:00:00"), clock("04:20:00"), core="10799.9994999999999999999999999")]
    )
    await ingest(sessions, record)
    with localcontext() as context:
        context.traps[Inexact] = trapped
        context.traps[InvalidOperation] = trapped
        span = SleepSession(start_time=MIDNIGHT, end_time=MIDNIGHT + timedelta(hours=4))
        result = sleep_measure(span, {"duration": "unknown"})
        assert result.seconds == 14400
        async with sessions() as session:
            assert await apple_sleep.sleep_days(session, MIDNIGHT, STOP, ZONE) == {DAY: 10799.999}
        assert not any(context.flags.values())


@pytest.mark.parametrize("binding", SLEEP_BINDINGS)
async def test_garmin_sleep_publication_identity(sessions, binding):
    await check_garmin_sleep_binding(sessions, binding)


@pytest.mark.parametrize(
    "units,quantity,micros",
    [("hr", "2.9999999996", 10799999999), ("s", "0.000000500000000000000000001", 1)],
)
async def test_sleep_quantity_inference(sessions, units, quantity, micros):
    from support.daily_validity_sleep import check_sleep_quantity_inference

    await check_sleep_quantity_inference(sessions, units, quantity, micros)


@pytest.mark.parametrize("case", ["invalid", "historical", "omitted"])
async def test_sleep_explicit_end_presence(sessions, case):
    from support.daily_validity_sleep import check_sleep_end_presence

    await check_sleep_end_presence(sessions, case)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("revision", None),
        ("unused-deep", 7200),
        ("unused-awake", 7200),
        ("negative-exponent", None),
        ("underflow", None),
        ("signed-zero", 0),
    ],
)
async def test_apple_sleep_numeric_errors(sessions, case, expected):
    from support.daily_validity_sleep import check_apple_sleep_numeric_errors

    await check_apple_sleep_numeric_errors(sessions, case, expected)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
async def test_apple_sleep_widens_at_awake_tail(sessions, reverse, replacement, monkeypatch):
    from support.daily_validity_sleep import check_apple_sleep_widening

    await check_apple_sleep_widening(sessions, reverse, replacement, monkeypatch)


async def test_apple_sleep_recovery_requires_latest_guard(sessions):
    from support.daily_validity_sleep import check_apple_sleep_recovery_guard

    await check_apple_sleep_recovery_guard(sessions)


async def test_sleep_demo_keeps_float_recipe(sessions):
    from support.daily_validity_sleep import check_sleep_demo_recipe

    await check_sleep_demo_recipe(sessions)


@pytest.mark.parametrize("site", [12, 13, 19])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_daily_scalar_order_and_exact_means(
    sessions, monkeypatch, clock, site, reverse, scan
):
    from support.daily_determinism import (
        check_apple_scalar_order_and_mean,
        check_google_summary_order,
    )

    if site == 19:
        await check_google_summary_order(sessions, monkeypatch, clock, reverse, scan)
    else:
        await check_apple_scalar_order_and_mean(sessions, site, reverse, scan)


@pytest.mark.parametrize("metric", ["steps", "resting_bpm", "hrv_ms", "spo2"])
@pytest.mark.parametrize("state", ["sole", "missing", "collision"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_daily_legacy_binding_collision(sessions, metric, state, reverse, scan):
    from support.daily_determinism import check_garmin_daily_binding

    await check_garmin_daily_binding(sessions, metric, state, reverse, scan)


@pytest.mark.parametrize("site", [15, 16, 17, 18])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scan", [False, True])
async def test_daily_exact_step_shares_and_masks(sessions, monkeypatch, reverse, site, scan):
    from support.daily_determinism import check_apple_step_shares, check_google_step_shares

    if site == 15:
        await check_google_step_shares(sessions, monkeypatch, reverse, scan)
    else:
        await check_apple_step_shares(sessions, monkeypatch, reverse, site, scan)


def test_daily_0063_upgrade_invalidate_downgrade(tmp_path, monkeypatch):
    from support.migration_chain import SELECTED_MIGRATION
    from support.sqlite_guards import definitions

    from app.models.derived_invalidation import GUARDS

    url = f"sqlite:///{tmp_path / 'daily-cutover.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)

    def catalog():
        with engine.connect() as connection:
            return connection.exec_driver_sql(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
            ).all()

    def check_catalog(rows, *, head):
        expected = definitions(GUARDS) if head else SELECTED_MIGRATION.IMMEDIATE_TRIGGERS
        assert {name: (table, sql) for name, table, sql in rows if name in expected} == expected

    try:
        check_daily_migration(Config("alembic.ini"), engine, catalog, check_catalog)
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_daily_0063_expiry_survives_impossible_counters(tmp_path, monkeypatch):
    from support.daily_method_cutover import check_impossible_counters

    url = f"sqlite:///{tmp_path / 'daily-counters.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        check_impossible_counters(Config("alembic.ini"), engine)
    finally:
        engine.dispose()
        get_settings.cache_clear()


@pytest.mark.parametrize("stage", [False, True])
async def test_daily_method_generation_isolation(sessions, stage):
    await check_generation_isolation(sessions, stage)


@pytest.mark.parametrize("case", ["normalized-quarantine", "night-version", "valid-tail"])
async def test_sleep_widening_scope(sessions, case):
    await check_sleep_widening_scope(sessions, case)


@pytest.mark.parametrize("write", ["quarantine", "equal-end-correction"])
async def test_awake_only_group_widening(sessions, write):
    await check_awake_only_group_widening(sessions, write)


# Unit G, row 11 step 16 (X): the package's partition of the cached daily methods on G.
# Steps 1-8 (repair) belong to the parked repair lanes; steps 9-15 and 17-21 have their named
# nodes added when the lanes whose checks they delegate to land.
async def test_daily_retained_method_partition(sessions, monkeypatch, tmp_path):
    await check_retained_method_partition(sessions, monkeypatch, tmp_path)
