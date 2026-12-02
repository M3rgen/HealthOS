from concurrent.futures import ThreadPoolExecutor

from app.core.request_limits import RequestBudget


def test_preflight_leaves_capacity_window_start_and_refusal_count_intact():
    current = [0.0]
    budget = RequestBudget(1, lambda: current[0])
    assert budget.retry_after(consume=False) is None
    assert budget.retry_after() is None
    assert budget.retry_after(consume=False) == 60
    assert budget.rejected == 0
    current[0] = 60
    assert budget.retry_after(consume=False) is None
    current[0] = 80
    assert budget.retry_after() is None
    current[0] = 120
    assert budget.retry_after() == 20 and budget.rejected == 1


def test_budget_is_atomic_across_threads_and_uses_monotonic_clock():
    current = [1000.0]
    budget = RequestBudget(7, lambda: current[0])
    with ThreadPoolExecutor(max_workers=12) as workers:
        results = list(workers.map(lambda _: budget.retry_after(), range(100)))
    assert results.count(None) == 7
    assert results.count(60) == 93
    current[0] += 59.25
    assert budget.retry_after() == 1
    current[0] += 0.75
    assert budget.retry_after() is None
