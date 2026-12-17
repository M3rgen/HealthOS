"""Closing round of unit E1: one publication gate (shared cases for both engines).

Every daily-derived consumer answers only from the request's sealed decision; a cached
card, a returned book or a handed-over count is a claim. Each case below warms an
intact answer, changes exactly one part (in storage, or in a returned object right
before it is consumed) and asserts the public answer."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from json import dumps, loads

import pytest
from derived_records import DAY, PHONE, T0, sleep, steps, store, summary
from interpretation_records import call
from sqlalchemy import text

from support.daily_admission import (
    _WITHDRAWN,
    QUERY_D,
    _direct_apple,
    _direct_demo,
    _displayed_claim,
    _forge_cached_result,
)

REST = "daily-resting-heart-rate"
HOUR = timedelta(hours=1)
BASES = ({}, {"basis": "streams"}, {"basis": "selected"})


def _selected_method() -> str:
    """The selected card's method id as the tree under test spells it (E1 alone: source-daily
    /13; joined with F: /15), never a literal."""
    from app.services.interpretation.canonical_daily import SELECTED_METHOD

    return SELECTED_METHOD


def rest(name="x", value=61, day=DAY):
    return summary(REST, name, day=day, beatsPerMinute=value)


def night(name, left, right, **payload):
    return sleep(name, T0 + left, T0 + right, **payload)


async def apple58(sessions):
    from apple_norm_records import quantity
    from test_apple_readers import ingest

    await ingest(sessions, quantity("RestingHeartRate", 58, "count/min", T0 + 8 * HOUR))


async def read(sessions, settings=None, **query):
    from app.services.umay.codex_health import read_health

    return await read_health(sessions, {**QUERY_D, **query}, settings=settings)


def mentions(found, number):
    """Whether any number in a JSON-like answer equals ``number``."""
    if isinstance(found, dict):
        return any(mentions(item, number) for item in found.values())
    if isinstance(found, list | tuple):
        return any(mentions(item, number) for item in found)
    return isinstance(found, int | float) and not isinstance(found, bool) and found == number


def values(answer):
    return [row.get("value") for row in answer.get("summaries", [])]


def attached(answer):
    return answer.get("selected_interpretation", {}).get("cells")


def drift(answer, label):
    """A refused derived read: the typed retry, no rows, cursor, candidates or selection."""
    assert answer.get("code") == "inputs_changed_retry", (label, answer)
    for name in ("summaries", "next_cursor", "selected_interpretation", "candidates"):
        assert name not in answer, (label, name, answer)


ISSUE = "selected_evidence_unavailable"


def issue_cells(metric, reason=ISSUE):
    return [{"date": str(DAY), "metric": metric, "missing_reason": reason}]


@contextmanager
def plans():
    """Record every window plan a read pays (the S-level handoff of ``load_paid``)."""
    from app.services.interpretation import interpretation_series

    found = []
    original = interpretation_series.load_paid

    async def observed(session, plan):
        found.append(plan)
        return await original(session, plan)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(interpretation_series, "load_paid", observed)
        yield found


def _handoff(change, target="replay_window"):
    """The real replay, then ``change(window)`` on its returned object immediately before
    any consumer reads it. ``change`` asserts that its target existed and returns the
    altered window."""
    from app.services.interpretation import interpretation_series

    original = getattr(interpretation_series, target)

    async def changed(session, plan, **kwargs):
        window = await original(session, plan, **kwargs)
        return change(window)

    return changed


@contextmanager
def handoff(change, target="replay_window"):
    from app.services.interpretation import interpretation_series

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(interpretation_series, target, _handoff(change, target))
        yield


# §4 · a declined rival never exempts the paid winner or a paid loser ---------------

RIVAL_CASES = (
    "winner-99-cap1",
    "winner-99-cap100",
    "clean-cap1",
    "apple-99-cap2",
    "apple-99-cap100",
    "clean-cap2",
    "loser-edit",
    "loser-duplicate",
    "loser-provider",
    "loser-missing",
)


def _rival_change(case):
    def change(result):
        cell = result["selected"]["resting_bpm"]
        if case.startswith("winner-99"):
            assert cell["value"] == 61
            cell["value"] = 99
        elif case.startswith("apple-99"):
            [apple] = [g for g in result["streams"] if g.get("provider") == "APPLE"]
            assert apple["value"] == 58
            apple["value"] = 99
        elif case == "loser-edit":
            assert cell["alternatives"][0]["value"] == 58
            cell["alternatives"][0]["value"] = 57
        elif case == "loser-duplicate":
            cell["alternatives"] = cell["alternatives"] * 2
        elif case == "loser-provider":
            assert cell["alternatives"][0]["provider"] == "APPLE"
            cell["alternatives"][0]["provider"] = "GARMIN"
        elif case == "loser-missing":
            assert cell["alternatives"]
            cell["alternatives"] = []
        else:
            raise AssertionError(case)

    return change


async def check_paid_rival_projection(sessions, monkeypatch, case):
    """Google FITBIT 61 (one or three summaries) beside Apple 58. A refused provider
    removes only its own claims: the paid winner and every paid loser are still compared
    whole, and a refused rival that could win keeps budget uncertainty."""
    from app.services.interpretation import daily_replay
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings()
    three = case.startswith(("apple-", "clean-cap2"))
    names = ("x0", "x1", "x2") if three else ("x",)
    await store(sessions, REST, *(rest(name) for name in names))
    await apple58(sessions)
    for args in BASES:
        warm = await read(sessions, settings, action="baseline", metric="resting_bpm", **args)
        assert 61 in values(warm), (args, warm)
    if not case.startswith("clean"):
        await _forge_cached_result(sessions, _rival_change(case))
    cap = int(case.rpartition("cap")[2]) if "cap" in case else 100
    monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", cap)
    answers = {}
    with plans() as found:
        for args in BASES:
            key = args.get("basis", "default")
            answers[key] = await read(
                sessions, settings, action="baseline", metric="resting_bpm", **args
            )
    google, apple = (DAY, "google.resting_bpm"), (DAY, "apple.resting_bpm")
    for plan in found:
        if cap == 1:
            assert google in plan.paid and plan.skipped.get(apple) == "input_budget_exceeded"
        elif cap == 2:
            assert apple in plan.paid and plan.skipped.get(google) == "input_budget_exceeded"
        else:
            assert google in plan.paid and apple in plan.paid
    default, streams, selected = answers["default"], answers["streams"], answers["selected"]
    if case.startswith("apple-99"):
        # A paid direct claim that differs from its replay: the whole read refuses, never 99.
        drift(streams, case)
        assert not mentions(answers, 99)
        return
    if case == "clean-cap2":
        # Google refused: streams carries only the paid Apple 58; the selection is
        # uncertain because the refused Google provider could win.
        assert values(streams) == [58], streams
        assert values(selected) == [], selected
        assert attached(selected) == issue_cells("resting_bpm", "input_budget_exceeded")
        return
    assert values(default) == [61], default
    expected_streams = [61] if cap == 1 else [58, 61]
    assert sorted(values(streams)) == expected_streams, streams
    if case == "clean-cap1":
        # The verified winner survives its losing rival's refusal.
        [cell] = attached(default)
        assert (cell["value"], cell["selected"]["provider"]) == (61, "GOOGLE"), default
        assert values(selected) == [61], selected
        return
    # The claim differs from the request's replay: a value-free issue on default and
    # selected, no selected row, never 99.
    assert attached(default) == issue_cells("resting_bpm"), default
    assert values(selected) == [], selected
    assert attached(selected) == issue_cells("resting_bpm"), selected
    assert not mentions([default, selected], 99)


async def check_null_winner_is_an_issue(sessions, case):
    """A cached selected sleep whose winner and value are nulled is a claim the replay
    contradicts: a value-free withdrawal (no session, total or proof), never ordinary
    absence. A real paid empty night stays the ordinary empty answer."""
    from support.daily_admission import _selected_sleep

    if case == "empty":
        found = await _selected_sleep(sessions, None)
        assert found == {
            "kind": "selected_sleep",
            "date": str(DAY),
            "state": "empty",
            "sessions_state": "none",
        }, found
        return
    await store(sessions, "sleep", night("n", timedelta(0), 3 * HOUR))
    found = await _selected_sleep(sessions, None)
    assert (found["state"], found["total_seconds"]) == ("listed", 10800), found

    def change(result):
        cell = result["selected"]["sleep_seconds"]
        assert cell["selected"] is not None and cell["value"] == 10800
        cell["selected"] = None
        cell["value"] = None

    await _forge_cached_result(sessions, change)
    found = await _selected_sleep(sessions, None)
    assert found == _WITHDRAWN, found


async def check_display_requires_row_links(sessions, monkeypatch, case):
    """The displayed winner is the legacy row whose own sealed links are the winner's:
    with the row's links cleared after construction the displayed baseline is ready, has
    no row and no position for it, and names the metric not comparable."""
    from app.services.interpretation import dashboard_baseline

    await store(sessions, REST, rest())
    context, claim = await _displayed_claim(sessions, "resting_bpm")
    original = dashboard_baseline.legacy_series
    cleared = []

    def forwarded(*args, **kwargs):
        series = original(*args, **kwargs)
        links = kwargs.get("links")
        if case == "cleared":
            assert links, "the row links were populated"
            links.clear()
            cleared.append(True)
        return series

    monkeypatch.setattr(dashboard_baseline, "legacy_series", forwarded)
    positions: dict = {}
    async with sessions() as session:
        answer = await dashboard_baseline.dashboard_baseline(
            session, DAY, "UTC", context=context, displayed=claim, row_indices=positions
        )
    assert answer["state"] == "ready", answer
    if case == "intact":
        assert positions == {"resting_bpm": 0} and answer["rows"][0]["value"] == 61, answer
        return
    assert cleared == [True]
    assert positions == {} and answer["rows"] == [], answer
    assert answer["not_comparable"] == {"resting_bpm": ISSUE}, answer


# §3 · the seal is complete both ways ---------------------------------------------------

SEAL_CASES = (
    "completed-missing",
    "completed-extra",
    "empty-omitted",
    "refused-reason",
    "cell-hollow",
    "cell-exchanged",
    "cell-duplicate-link",
    "winner-missing",
    "method-missing",
    "apple-streams",
    "apple-cell",
    "intact",
)


def _seal_change(case):
    def change(window):
        books = dict(window.books)
        book = books[DAY]
        if case == "completed-missing":
            occurrence = (DAY, "google.resting_bpm")
            assert occurrence in window.completed
            return replace(window, completed=window.completed - {occurrence})
        if case == "completed-extra":
            occurrence = (DAY, "fit.resting_bpm")
            assert occurrence not in window.completed
            return replace(window, completed=window.completed | {occurrence})
        if case == "empty-omitted":
            empties = sorted(o for o in window.completed if o[1] == "garmin.resting_bpm")
            assert empties, sorted(window.completed)
            return replace(window, completed=window.completed - {empties[0]})
        if case == "refused-reason":
            [occurrence] = [o for o in window.refused if o[1] == "apple.resting_bpm"]
            return replace(window, refused={**window.refused, occurrence: "not_requested"})
        winner = book.winners[DAY, "resting_bpm"]
        if case == "cell-hollow":
            assert book.cells[winner]
            books[DAY] = replace(book, cells={**book.cells, winner: ()})
        elif case == "cell-exchanged":
            [other] = [
                cell for cell in book.cells if cell != winner and cell.metric == "resting_bpm"
            ]
            cells = {**book.cells, winner: book.cells[other], other: book.cells[winner]}
            books[DAY] = replace(book, cells=cells)
        elif case == "cell-duplicate-link":
            links = book.cells[winner]
            books[DAY] = replace(book, cells={**book.cells, winner: (*links, links[0])})
        elif case == "winner-missing":
            winners = {k: v for k, v in book.winners.items() if k != (DAY, "resting_bpm")}
            books[DAY] = replace(book, winners=winners)
        elif case == "method-missing":
            slices = [
                k
                for k in book.reductions
                if k[0].metric == "resting_bpm" and k[1] == "scientific" and k[2] is not None
            ]
            assert slices
            books[DAY] = replace(
                book, reductions={k: v for k, v in book.reductions.items() if k != slices[0]}
            )
        elif case == "apple-streams":
            apple = [k for k in book.streams if k.provider == "APPLE"]
            assert apple
            books[DAY] = replace(
                book, streams={k: v for k, v in book.streams.items() if k not in apple}
            )
        elif case == "apple-cell":
            apple = [cell for cell in book.cells if cell.provider == "APPLE"]
            assert apple
            books[DAY] = replace(
                book, cells={k: v for k, v in book.cells.items() if k not in apple}
            )
        else:
            raise AssertionError(case)
        return replace(window, books=books)

    return change


async def check_seal_is_complete_both_ways(sessions, monkeypatch, case):
    """Remove (or add) exactly one part of a successful replay after it returns and before
    any consumer: every requested occurrence is completed or refused (an empty completion
    included), every cell has its non-empty ordered links, every winner its cell, every
    stream its slices. A changed seal refuses the whole read on every basis; the intact
    one answers 61 everywhere."""
    from app.services.interpretation import daily_replay
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings()
    metric, bases = "resting_bpm", BASES
    if case.startswith("apple-"):
        # Apple alone: the scientific (Google) basis has nothing to read.
        await _direct_apple(sessions)
        bases = BASES[1:]
    else:
        await store(sessions, REST, rest())
        if case in {"refused-reason", "cell-exchanged"}:
            await apple58(sessions)
    for args in bases:
        warm = await read(sessions, settings, action="baseline", metric=metric, **args)
        assert values(warm), (args, warm)
    if case == "refused-reason":
        monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", 1)
    if case == "intact":
        for args in bases:
            answer = await read(sessions, settings, action="baseline", metric=metric, **args)
            assert values(answer) == [61], (args, answer)
        return
    with handoff(_seal_change(case)):
        for args in bases:
            answer = await read(sessions, settings, action="baseline", metric=metric, **args)
            drift(answer, (case, args))
    again = await read(sessions, settings, action="baseline", metric=metric, **bases[-1])
    assert values(again), again


DEMO_CASES = ("intact", "projected-slice")


async def check_demo_sealed_night(sessions, case):
    """The sample data's night is sealed like every direct stream: streams and selected
    sleep baselines both 23,543 s on D and the selected sleep listed with the same total;
    removing only Demo's projected slice refuses all three."""
    from support.daily_validity_sleep import apple_settings

    await _direct_demo(sessions)
    settings = apple_settings()

    async def reads():
        streams = await read(
            sessions, settings, action="baseline", metric="sleep_seconds", basis="streams"
        )
        selected = await read(
            sessions, settings, action="baseline", metric="sleep_seconds", basis="selected"
        )
        sleep_read = await read(sessions, settings, action="sleep", basis="selected")
        return streams, selected, sleep_read

    streams, selected, sleep_read = await reads()
    for answer in (streams, selected, sleep_read):
        assert "summaries" in answer, answer
    demo = [
        row
        for row in streams["summaries"]
        if row["date"] == str(DAY) and row.get("provider") == "DEMO"
    ]
    assert [row["value"] for row in demo] == [23543], streams
    assert [row["value"] for row in selected["summaries"] if row["date"] == str(DAY)] == [23543], (
        selected
    )
    [listed] = [row for row in sleep_read["summaries"] if row["date"] == str(DAY)]
    assert (listed["state"], listed["provider"], listed["total_seconds"]) == (
        "listed",
        "DEMO",
        23543,
    ), listed
    assert listed["total_evidence"]["count"] >= 1 and listed["sessions"], listed
    if case == "intact":
        return

    def without_demo(window):
        books = dict(window.books)
        book = books[DAY]
        slices = [k for k in book.reductions if k[1] == "projected" and k[0].provider == "DEMO"]
        assert slices, list(book.reductions)
        books[DAY] = replace(
            book, reductions={k: v for k, v in book.reductions.items() if k not in slices}
        )
        return replace(window, books=books)

    with handoff(without_demo):
        for label, answer in zip(("streams", "selected", "sleep"), await reads(), strict=True):
            drift(answer, label)


# §2 · requested occurrences are frozen before membership --------------------------------

OCCURRENCE_CASES = ("empty-to-61", "apple-empty", "membership-moved")


async def check_requested_occurrences(sessions, case):
    """A day planned and saved empty, then given a real input: the stored result swapped
    back to the saved empty one (under the new revision) is a claim of emptiness, never
    evidence of it. Every requested scope is checked against its own descriptors, so
    default, streams and selected refuse (and V, and the daily transfer goes stale)."""
    from sqlalchemy import select

    from app.models.derived import DerivedDay
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import dashboard_baseline
    from app.services.interpretation.canonical_daily import SELECTED_METHOD
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings()
    if case == "membership-moved":
        await store(sessions, REST, rest("a", 61, DAY - timedelta(days=1)))
    with plans() as found:
        for args in BASES:
            await read(sessions, settings, action="baseline", metric="resting_bpm", **args)
    if case != "membership-moved":
        # Every requested scope of the empty day was checked empty at zero cost.
        for plan in found:
            empty = getattr(plan, "checked_empty", frozenset())
            for scope in ("google.resting_bpm", "apple.resting_bpm"):
                assert (DAY, scope) in empty and (DAY, scope) not in plan.paid, (scope, plan)
            assert not plan.ledger.inputs
    saved = {}
    async with sessions() as session:
        for row in (await session.scalars(select(DerivedDay))).all():
            if row.method.startswith(f"{SELECTED_METHOD}:"):
                saved[row.day] = deepcopy(row.result)
    assert DAY in saved
    if case == "empty-to-61":
        await store(sessions, REST, rest())
        expected = 61
    elif case == "apple-empty":
        await apple58(sessions)
        expected = 58
    else:
        # The prior day's input moves onto D (the same record, a new version).
        await store(sessions, REST, rest("a", 61, DAY))
        expected = 61
    streams = await read(
        sessions, settings, action="baseline", metric="resting_bpm", basis="streams"
    )
    assert expected in values(streams), streams

    async def swap():
        async with sessions.begin() as session:
            for row in (await session.scalars(select(DerivedDay))).all():
                if row.method.startswith(f"{SELECTED_METHOD}:") and row.day in saved:
                    row.result = deepcopy(saved[row.day])

    await swap()
    for args in BASES:
        answer = await read(sessions, settings, action="baseline", metric="resting_bpm", **args)
        drift(answer, (case, args))
    context = selected_build_context(settings)
    async with sessions() as session:
        plain = await dashboard_baseline.dashboard_baseline(session, DAY, "UTC", context=context)
    assert (plain["state"], plain["refusal"], plain["rows"]) == (
        "refused",
        "inputs_changed_retry",
        [],
    ), plain
    daily = await read(sessions, settings, action="daily")
    [card] = [item for item in daily["derived"]["days"] if item["date"] == str(DAY)]
    assert card["state"] == "stale" and card.get("result") is None, card


async def check_scoped_sleep_spend(sessions, monkeypatch, case):
    """A sleep read pays for sleep only: with room for one row, rest 61 (smaller) beside
    the 3-hour night does not displace the night. Default sleep answers 10,500 s and
    selected sleep lists 10,500 s with only the night paid and decoded; with room below
    the night itself both refuse with the explicit budget reason."""
    from app.services.interpretation import daily_replay

    await store(sessions, REST, rest())
    await store(
        sessions,
        "sleep",
        night("long-name" + "z" * 100, timedelta(0), 3 * HOUR, summary={"minutesAsleep": 175}),
    )
    for args in ({}, {"basis": "selected"}):
        assert (await call(sessions, "sleep", **args))["summaries"]
    if case == "below-night":
        monkeypatch.setattr(daily_replay, "MAX_INPUT_BYTES", 300)
    monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", 1)
    with plans() as found:
        default = await call(sessions, "sleep")
        selected = await call(sessions, "sleep", basis="selected")
    if case == "below-night":
        assert default.get("code") == "input_budget_exceeded", default
        [issue] = selected["summaries"]
        assert issue["state"] == "uncertain" and issue["reason"] == "input_budget_exceeded", issue
        return
    for plan in found:
        assert {scope for _, scope in plan.paid} == {"google.sleep_seconds"}, plan.paid
        assert not plan.skipped, plan.skipped
    assert values(default) == [10500], default
    [listed] = selected["summaries"]
    assert (listed["state"], listed["total_seconds"]) == ("listed", 10500), listed


REFUSED_SURFACE_CASES = ("apple-sleep", "rest-cap-2", "empty", "partial")


async def check_refused_surface_says_budget(sessions, monkeypatch, case):
    """When the surface a read asks for has no eligible answer because the budget refused
    its inputs, the answer says ``input_budget_exceeded``, whatever another provider was
    paid for: Apple's night paid and Google's refused under one row for the default sleep
    surface; three Google rest rows refused beside a paid Apple 58 under two rows for the
    default science. A truly empty window still says it is empty, and a window with a
    refused night beside an eligible one still answers."""
    from app.services.interpretation import daily_replay
    from support.daily_validity_sleep import add_projections, apple_settings, projection

    settings = apple_settings()
    query: dict = {"action": "sleep"}
    if case == "apple-sleep":
        await add_projections(
            sessions,
            [
                projection(
                    "x",
                    T0 + HOUR,
                    T0 + 4 * HOUR,
                    source_record_id="hae:x:night",
                    duration_seconds=10800,
                )
            ],
            False,
        )
        await store(sessions, "sleep", night("g" * 400, 6 * HOUR, 10 * HOUR, note="p" * 400))
        cap = 1
    elif case == "rest-cap-2":
        await store(sessions, REST, *(rest(f"x{i}") for i in range(3)))
        await apple58(sessions)
        query = {"action": "baseline", "metric": "resting_bpm"}
        cap = 2
    elif case == "partial":
        await store(sessions, "sleep", night("g" * 400, 6 * HOUR, 10 * HOUR, note="p" * 400))
        await store(sessions, "sleep", night("small", -20 * HOUR, -17 * HOUR))
        query["start_date"] = str(DAY - timedelta(days=1))
        cap = 1
    else:
        cap = 1
    warm = await read(sessions, settings, **query)
    if case in {"apple-sleep", "rest-cap-2", "partial"}:
        assert warm.get("summaries"), warm
    monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", cap)
    answer = await read(sessions, settings, **query)
    if case == "empty":
        assert answer.get("reason_codes") == ["no_eligible_evidence_in_window"], answer
        assert "input_budget_exceeded" not in dumps(answer), answer
    elif case == "partial":
        assert answer.get("summaries"), answer
        assert answer.get("code") is None, answer
    else:
        assert answer.get("code") == "input_budget_exceeded", (case, answer)
        assert not answer.get("summaries"), answer


# B3 · the admitted live winner and the replayed cell agree, or the day is stale ----------

ROLLBACK_CASES = ("night", "two-nights", "step", "step-edge")


async def check_rollback_day_agrees_with_live(sessions, case):
    """An ordinary archive on a midnight-rollback day (Goose Bay, 31 Oct to 1 Nov 2009):
    the live view and the replay read the civil window differently. While the admitted
    live winner and the replayed cell disagree the day is stale (retry), never current
    with another value; a day both read alike stays current."""
    from datetime import UTC, datetime

    from derived_records import sleep as google_sleep

    from support.daily_admission import SPLIT_DAY, SPLIT_ZONE

    def at(day, hour, minute=0):
        return datetime(2009, 10 if day == 31 else 11, day, hour, minute, tzinfo=UTC)

    if case == "step":
        await store(sessions, "steps", steps("s", 61, at(1, 3, 6), at(1, 4, 6)))
    elif case == "step-edge":
        # C3: one input across the repeated hour, paid on both dates (02:30-03:30 UTC).
        await store(sessions, "steps", steps("s", 61, at(1, 2, 30), at(1, 3, 30)))
    else:
        await store(sessions, "sleep", google_sleep("n", at(1, 2, 30), at(1, 3, 30)))
    if case == "two-nights":
        await store(sessions, "sleep", google_sleep("m", at(31, 14, 30), at(31, 18, 30)))
    query = {
        "action": "daily",
        "start_date": str(SPLIT_DAY),
        "end_date": str(SPLIT_DAY + timedelta(days=1)),
        "timezone": SPLIT_ZONE,
    }
    for _ in range(2):  # cold, then warm
        reply = await read(sessions, **query)
        cards = {card["date"]: card for card in reply["derived"]["days"]}
        rows = {row["date"]: row for row in reply["days"]}
        metric = "steps" if case.startswith("step") else "sleep_seconds"
        for day, card in cards.items():
            if card["state"] != "current":
                assert card["reason_codes"] == ["inputs_changed_retry"], card
                continue
            cell = card["result"]["selected"][metric]
            live = rows[day]["selection"][metric]
            assert cell["value"] == live["value"], (case, day, cell, live)
            assert cell["selected"] == live["selected"], (case, day, cell, live)
        assert cards[str(SPLIT_DAY)]["state"] == "stale", (case, cards[str(SPLIT_DAY)])
        if case == "step-edge":
            # The next date stays current with its own minute (1).
            following = cards[str(SPLIT_DAY + timedelta(days=1))]
            assert following["state"] == "current", following
            assert following["result"]["selected"]["steps"]["value"] == 1, following


# C2 · a saved choice on a night that does not list its sessions ---------------------------


async def check_choice_on_over_limit_night(sessions):
    """An ordinary saved main choice on a night that grows past 256 sessions: the selected
    sleep read answers the over-limit total (the choice applies only to a group that lists
    its sessions, as the build's ``_sleep`` does), before and after a daily read."""
    from app.services.dashboard_views.sleep_sessions import (
        SleepChoiceQuery,
        choose_main_sleep,
        sleep_view,
    )
    from app.services.readers import DashboardQuery

    await store(sessions, "sleep", night("main", HOUR, 5 * HOUR))
    query = {"action": "sleep", "basis": "selected"}

    async with sessions.begin() as session:
        view = (await sleep_view(session, query=DashboardQuery(DAY, 1, "UTC")))["days"][0]
        [row] = view["sessions"]
        await choose_main_sleep(session, query=SleepChoiceQuery(DAY, "UTC", row["key"], "main"))
    [listed] = (await read(sessions, **query))["summaries"]
    assert (listed["state"], listed["main_by"], listed["total_seconds"]) == (
        "listed",
        "user",
        14400,
    ), listed
    await store(
        sessions,
        "sleep",
        *(
            night(f"tick{i}", timedelta(seconds=2 * i), timedelta(seconds=2 * i + 1))
            for i in range(256)
        ),
    )
    for _ in range(2):
        answer = await read(sessions, **query)
        [found] = answer.get("summaries") or [answer]
        assert (found.get("state"), found.get("total_seconds")) == ("over_limit", 14656), answer
        daily = await read(sessions, action="daily")
        [card] = daily["derived"]["days"]
        assert card["state"] == "current", card


# A3 · a stored card is no authority over its own exclusion -------------------------------

STORED_CARD_CASES = (
    "skip-with-member",
    "missing-metric",
    "malformed-skipped",
    "withheld-choice",
    "type-bool",
    "type-int",
    "type-stream",
)


def _stored_change(case):
    def change(result):
        if case == "skip-with-member":
            # A budget refusal declared for a scope whose paid member is still listed.
            result["scope"]["skipped"].append(["google.resting_bpm", "input_budget_exceeded"])
        elif case == "missing-metric":
            del result["selected"]["resting_bpm"]
        elif case == "malformed-skipped":
            result["scope"]["skipped"].append(["google.resting_bpm"])
        elif case == "withheld-choice":
            sleep_cell = result["sleep"]
            assert sleep_cell["state"] == "listed" and sleep_cell["choice_stale"] is True
            result["sleep"] = sleep_cell | {
                "state": "daily_total_only",
                "sessions": [],
                "main_session_key": None,
                "main_by": None,
                "choice_stale": False,
            }

    return change


def _typed_change(case):
    """The stored card's evidence count or value in another JSON type (``true`` for 1,
    ``61`` for ``61.0``), written to storage alone."""

    def change(result):
        if case == "type-stream":
            [stream] = [group for group in result["streams"] if group["metric"] == "resting_bpm"]
            assert stream["value"] == 61 and isinstance(stream["value"], float), stream
            stream["value"] = 61
            return
        cell = result["selected"]["resting_bpm"]
        if case == "type-bool":
            assert cell["evidence"]["count"] == 1
            cell["evidence"] = cell["evidence"] | {"count": True}
        else:
            assert cell["value"] == 61 and isinstance(cell["value"], float)
            cell["value"] = 61

    return change


async def _forge_typed(sessions, change):
    """``_forge_cached_result`` for a change Python equality cannot see (``true`` for
    ``1``): the column is marked written, so storage receives the new JSON spelling."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from app.models.derived import DerivedDay

    async with sessions.begin() as session:
        for row in (await session.scalars(select(DerivedDay))).all():
            if row.method.startswith(f"{_selected_method()}:") and row.day == DAY:
                result = loads(dumps(row.result))
                change(result)
                row.result = result
                flag_modified(row, "result")
    async with sessions() as session:
        stored = await session.scalar(
            select(DerivedDay.result).where(
                DerivedDay.day == DAY, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
    assert dumps(stored, sort_keys=True) == dumps(result, sort_keys=True), "not stored"


async def check_stored_card_is_not_authority(sessions, case):
    """A stored card cannot declare its own exclusion or change a choice fact: a budget
    refusal added for a scope whose member is still paid is drift on every base (not an
    empty answer) and a stale daily day; a missing selected metric or a malformed skipped
    entry is a typed refusal, never an exception; a withheld night cannot flip the choice
    flag it keeps; a count or value in another JSON type is not the replay's."""
    if case == "withheld-choice":
        from support.daily_admission import WAKE_CHOICE_FIXTURES, _choice_window

        await _choice_window(sessions, **WAKE_CHOICE_FIXTURES["stale"])
        query = {"action": "sleep", "basis": "selected"}
        clean = await read(sessions, **query)
        [listed] = clean["summaries"]
        assert (listed["state"], listed["choice_stale"]) == ("listed", True), listed
        await _forge_cached_result(sessions, _stored_change(case))
        from app.services.interpretation import interpretation_series

        publications = []
        original = interpretation_series.publish

        def observed(*args, **kwargs):
            # Observes the gate's own decision; changes nothing.
            publications.append(original(*args, **kwargs))
            return publications[-1]

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(interpretation_series, "publish", observed)
            answer = await read(sessions, **query)
        # The gate itself withdraws the night: its flag differs from the generated
        # withheld projection of the replayed group.
        assert publications and all(DAY in found.sleep_withdrawn for found in publications)
        found = [row for row in answer.get("summaries", ()) if row.get("date") == str(DAY)]
        assert all(row.get("state") != "daily_total_only" for row in found), answer
        assert all(row.get("choice_stale") is not False for row in found), answer
        return
    await store(sessions, REST, rest())
    for args in BASES:
        assert values(await call(sessions, "baseline", metric="resting_bpm", **args)), args
    before = await read(sessions, action="daily")
    assert [card["state"] for card in before["derived"]["days"]] == ["current"], before
    if case == "type-stream":
        # A stored Google stream in another JSON type is not the replay's stream.
        await _forge_typed(sessions, _typed_change(case))
        for args in BASES:
            answer = await call(sessions, "baseline", metric="resting_bpm", **args)
            assert answer.get("code") == "inputs_changed_retry", (args, answer)
        daily = await read(sessions, action="daily")
        [card] = daily["derived"]["days"]
        assert card["state"] == "stale" and card["result"] is None, card
        return
    if case.startswith("type-"):
        # A claim in another JSON type is not the replay's: the selected cell is withdrawn
        # value-free (the default and stream answers are the replay's own 61).
        await _forge_typed(sessions, _typed_change(case))
        withdrawn = {
            "date": str(DAY),
            "metric": "resting_bpm",
            "missing_reason": "selected_evidence_unavailable",
        }
        for args in BASES:
            answer = await call(sessions, "baseline", metric="resting_bpm", **args)
            assert '"count": true' not in dumps(answer), answer
            assert '"evidence_count": true' not in dumps(answer), answer
            if args:
                assert values(answer) == ([] if args["basis"] == "selected" else [61]), answer
            if args != {"basis": "streams"}:
                assert withdrawn in answer["selected_interpretation"]["cells"], (args, answer)
        daily = await read(sessions, action="daily")
        [card] = daily["derived"]["days"]
        assert card["state"] == "stale" and card["result"] is None, (case, card)
        return
    await _forge_cached_result(sessions, _stored_change(case))
    for args in BASES:
        answer = await call(sessions, "baseline", metric="resting_bpm", **args)
        assert answer.get("code") == "inputs_changed_retry", (case, args, answer)
    daily = await read(sessions, action="daily")
    [card] = daily["derived"]["days"]
    assert card["state"] == "stale" and card["result"] is None, (case, card)


# B1, B2 · the stored accounting certifies nothing ---------------------------------------

ACCOUNTING_CASES = (
    "duplicate",
    "manual-removed",
    "manual-ghost",
    "apple-cleared",
    "apple-charge",
)
# The reproductions of B1 the read cannot refuse without a charge read of the direct and
# manual candidates (an arm per archive of the item statement): a member no candidate
# stands for, and a direct charge. Known limits, owner's decision.
ACCOUNTING_OPEN = frozenset({"manual-ghost", "apple-charge"})


def _accounting_change(case):
    def change(result):
        members = result["_scoped_input_members"]
        if case == "duplicate":
            [entry] = members
            members.append(list(entry))
            result["input_rows"], result["input_bytes"] = 2, 2 * entry[2]
        elif case == "manual-removed":
            [entry] = [entry for entry in members if entry[0] == "manual_measurements"]
            members.remove(entry)
            result["input_rows"] -= 1
            result["input_bytes"] -= entry[2]
        elif case == "manual-ghost":
            members.append(["manual_measurements", "00000000-0000-0000-0000-000000000001", 0, []])
            result["input_rows"] = 1
        elif case == "apple-cleared":
            apple = [entry for entry in members if any(n.startswith("apple.") for n in entry[3])]
            assert len(apple) == 2, members
            for entry in apple:
                members.remove(entry)
            result["input_rows"], result["input_bytes"] = len(members), 0
        else:
            raw = [entry for entry in members if entry[0] == "apple_raw_records"]
            assert len(raw) == 1, members
            result["input_bytes"] += 70_000 - raw[0][2]
            raw[0][2] = 70_000

    return change


async def check_stored_accounting_certifies_nothing(sessions, case):
    """The public input count and size and the private member list are the independent
    plan's: a duplicated member, a member no candidate stands for, a cleared direct
    member, a removed manual member or a changed direct charge (each with the totals
    adjusted to match) is a changed day, never current."""
    from support.daily_validity_sleep import apple_settings

    settings = apple_settings()
    if case == "duplicate":
        await store(sessions, REST, rest())
    elif case.startswith("apple"):
        await apple58(sessions)
    elif case == "manual-removed":
        from derived_records import manual

        await manual(sessions, Decimal("70.5"))
    warm = await read(sessions, settings, action="daily")
    [card] = warm["derived"]["days"]
    assert card["state"] == "current", card
    await _forge_typed(sessions, _accounting_change(case))
    reply = await read(sessions, settings, action="daily")
    [card] = reply["derived"]["days"]
    assert card["state"] == "stale" and card.get("result") is None, (case, card)


SECOND_BATCH_CASES = ("stored-refusal", "removed-membership")


async def check_second_batch_occurrence_is_proven(sessions, monkeypatch, case):
    """A step across midnight is paid on both dates; at one slot per batch each date is
    its own batch. A stored refusal of the second date's steps (B2: the pre-step card
    kept beside the new accounting) or a removed second membership cannot remove the
    second occurrence from the check: the second date is never current without it."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from app.models.derived import DerivedDay
    from app.services.interpretation import daily_replay

    previous = DAY - timedelta(days=1)
    await store(sessions, REST, rest("a", 60, previous), rest("b", 61, DAY))
    query = {"action": "daily", "start_date": str(previous), "end_date": str(DAY)}
    await read(sessions, **query)

    async def stored(day):
        async with sessions() as session:
            row = await session.scalar(
                select(DerivedDay).where(
                    DerivedDay.day == day, DerivedDay.method.startswith(f"{_selected_method()}:")
                )
            )
            return loads(dumps(row.result))

    clean = await stored(DAY)
    await store(sessions, "steps", steps("x", 40, T0 - HOUR / 2, T0 + HOUR / 2))
    warm = await read(sessions, **query)
    for row in warm["days"]:
        assert row["selection"]["steps"]["value"] == 20, row
    current = await stored(DAY)
    if case == "stored-refusal":
        forged = clean | {
            name: current[name] for name in ("_scoped_input_members", "input_rows", "input_bytes")
        }
        forged["scope"]["skipped"] = sorted(
            [*forged["scope"]["skipped"], ["google.steps", "input_budget_exceeded"]]
        )
        forged["selected"]["steps"]["missing_reason"] = "input_budget_exceeded"
    else:
        forged = current
        members = forged["_scoped_input_members"]
        [step] = [entry for entry in members if "google.steps" in entry[3]]
        members.remove(step)
        forged["input_rows"] -= 1
        forged["input_bytes"] -= step[2]
    async with sessions.begin() as session:
        row = await session.scalar(
            select(DerivedDay).where(
                DerivedDay.day == DAY, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
        row.result = forged
        flag_modified(row, "result")
    monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", 2)
    reply = await read(sessions, **query)
    cards = {card["date"]: card for card in reply["derived"]["days"]}
    assert cards[str(DAY)]["state"] == "stale", (case, cards[str(DAY)])
    assert cards[str(DAY)]["result"] is None, cards[str(DAY)]


# C1 (review C): a stored card altered in several fields at once so that it stays
# consistent with itself (an earlier card of the day put back, with a refusal of the scope
# whose input it lacks). Known limit until the stored card is sealed: strict xfail.
COHERENT_CASES = ("empty", "apple-58-for-61", "google-61-for-58", "two-date")


async def _day_result(sessions, day):
    from sqlalchemy import select

    from app.models.derived import DerivedDay

    async with sessions() as session:
        result = await session.scalar(
            select(DerivedDay.result).where(
                DerivedDay.day == day, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
    return loads(dumps(result))


async def _put_back(sessions, day, earlier, scope):
    """The earlier stored result of ``day`` written over the current one (whose revisions
    stay), with a sorted budget refusal of ``scope`` (and the budget reason on its cell
    when that has no winner)."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from app.models.derived import DerivedDay

    forged = loads(dumps(earlier))
    forged["scope"]["skipped"] = sorted([*forged["scope"]["skipped"], [scope, BUDGET]])
    cell = forged["selected"][scope.partition(".")[2]]
    if cell["selected"] is None:
        # A refused metric without a winner says the budget; a cell with a winner (the
        # earlier provider's) stays intact.
        cell["missing_reason"] = BUDGET
    async with sessions.begin() as session:
        row = await session.scalar(
            select(DerivedDay).where(
                DerivedDay.day == day, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
        row.result = forged
        flag_modified(row, "result")


BUDGET = "input_budget_exceeded"


async def check_coherent_stored_card(sessions, monkeypatch, case):
    """Review C's C1: an earlier card of the day put back with a refusal of the scope
    whose input it lacks is consistent with itself; the day must not be current with the
    earlier value (the read cannot recompute a build refusal without a seal)."""
    from app.core.config import Settings
    from app.services.interpretation import daily_replay

    sources = "apple"
    order = None
    query: dict = {"action": "daily"}
    day = DAY
    if case == "empty":
        settings = Settings(_env_file=None, app_env="test", healthos_sources=sources)
        await read(sessions, settings, **query)
        earlier = await _day_result(sessions, day)
        await store(sessions, REST, rest())
        scope = "google.resting_bpm"
    elif case == "apple-58-for-61":
        settings = Settings(_env_file=None, app_env="test", healthos_sources=sources)
        await apple58(sessions)
        await read(sessions, settings, **query)
        earlier = await _day_result(sessions, day)
        await store(sessions, REST, rest())
        scope = "google.resting_bpm"
    elif case == "google-61-for-58":
        order = "HEALTH_KIT,FITBIT"
        settings = Settings(
            _env_file=None,
            app_env="test",
            healthos_sources=sources,
            source_precedence_health=order,
        )
        await store(sessions, REST, rest())
        await read(sessions, settings, **query)
        earlier = await _day_result(sessions, day)
        await apple58(sessions)
        scope = "apple.resting_bpm"
    else:
        settings = None
        previous = DAY - timedelta(days=1)
        query = {"action": "daily", "start_date": str(previous), "end_date": str(DAY)}
        await store(sessions, REST, rest("a", 60, previous), rest("b", 61, DAY))
        await read(sessions, **query)
        earlier = await _day_result(sessions, day)
        await store(sessions, "steps", steps("x", 40, T0 - HOUR / 2, T0 + HOUR / 2))
        scope = "google.steps"
    warm = await read(sessions, settings, **query)
    assert all(card["state"] == "current" for card in warm["derived"]["days"]), warm
    await _put_back(sessions, day, earlier, scope)
    if case == "two-date":
        monkeypatch.setattr(daily_replay, "MAX_INPUT_RECORDS", 2)
    reply = await read(sessions, settings, **query)
    cards = {card["date"]: card for card in reply["derived"]["days"]}
    assert cards[str(day)]["state"] == "stale", (case, cards[str(day)])


# Review C, class 2: malformed stored shapes stop at the form checks, never in a parser.
MALFORMED_CASES = (
    "integer-raw-id",
    "integer-32-digits",
    "membership-x",
    "no-sleep-winner-key",
    "null-session",
)


async def check_malformed_card_shape(sessions, case):
    """One warm Google night; one stored shape broken in storage alone. The daily read
    leaves the day stale and the selected sleep read refuses or withholds it: no
    exception escapes (``ValueError``, unpacking, ``KeyError``, ``AttributeError``)."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from app.models.derived import DerivedDay

    await store(sessions, "sleep", night("n", HOUR, 5 * HOUR))
    sleep_query = {"action": "sleep", "basis": "selected"}
    [listed] = (await read(sessions, **sleep_query))["summaries"]
    assert listed["state"] == "listed", listed
    async with sessions.begin() as session:
        row = await session.scalar(
            select(DerivedDay).where(
                DerivedDay.day == DAY, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
        result = loads(dumps(row.result))
        members = result["_scoped_input_members"]
        if case == "integer-raw-id":
            members[0][1] = 7
        elif case == "integer-32-digits":
            # Parses as a UUID's 32 hex digits, but is no stored spelling of a raw key.
            members[0][1] = int("1" * 32)
        elif case == "membership-x":
            result["_scoped_input_members"] = [["x"]]
        elif case == "no-sleep-winner-key":
            del result["selected"]["sleep_seconds"]["selected"]
        else:
            result["sleep"]["sessions"][0] = None
        row.result = result
        flag_modified(row, "result")
    daily = await read(sessions, action="daily")
    [card] = daily["derived"]["days"]
    assert card["state"] == "stale" and card["result"] is None, (case, card)
    answer = await read(sessions, **sleep_query)
    if answer.get("code") is None:
        [found] = answer["summaries"]
        assert found["state"] == "uncertain", (case, answer)
    else:
        assert answer["code"] == "inputs_changed_retry", (case, answer)


PLANNING_CASES = ("shared-size", "negative-charge", "bad-identifier")


async def check_planning_on_damaged_accounting(sessions, case):
    """Stored accounting the planning cannot stand on (a shared input charged differently
    on its second date, a negative manual charge, an identifier no table spells) gives a
    typed stale day after at most two attempts: no exception before the attempt starts,
    no validation error."""
    from derived_records import manual
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from app.models.derived import DerivedDay

    previous = DAY - timedelta(days=1)
    query = {"action": "daily", "start_date": str(previous), "end_date": str(DAY)}
    if case == "negative-charge":
        await manual(sessions, Decimal("70.5"))
    else:
        await store(sessions, "steps", steps("x", 40, T0 - HOUR / 2, T0 + HOUR / 2))
    warm = await read(sessions, **query)
    assert {card["state"] for card in warm["derived"]["days"]} == {"current"}, warm
    async with sessions.begin() as session:
        row = await session.scalar(
            select(DerivedDay).where(
                DerivedDay.day == DAY, DerivedDay.method.startswith(f"{_selected_method()}:")
            )
        )
        result = loads(dumps(row.result))
        [entry] = [
            entry
            for entry in result["_scoped_input_members"]
            if entry[0]
            == ("manual_measurements" if case == "negative-charge" else "raw_health_data")
        ]
        if case == "shared-size":
            entry[2] += 1
            result["input_bytes"] += 1
        elif case == "negative-charge":
            entry[2] = -1
        else:
            entry[1] = "not-a-key"
        row.result = result
        flag_modified(row, "result")
    reply = await read(sessions, **query)
    cards = {card["date"]: card for card in reply["derived"]["days"]}
    assert cards[str(DAY)]["state"] == "stale", (case, cards[str(DAY)])
    assert cards[str(DAY)]["reason_codes"] == ["inputs_changed_retry"], cards[str(DAY)]


# §5 · method decisions and sleep evidence are produced once -------------------------------


async def check_interval_method_support(sessions, case):
    """Unequal adjacent additive operands of one method are no scalar conflict: 1 + 2 = 3
    without ``conflicting_values`` beside a rejected −1 of another method; fifteen days of
    700 + 701 keep 14 support days (eligible) on every basis after a −1 hour under another
    method on D−1, with the method break retained on scientific history."""
    if case == "veto":
        await store(
            sessions,
            "steps",
            *(
                _method(steps(name, value, T0 + n * HOUR, T0 + (n + 1) * HOUR), method)
                for n, (name, value, method) in enumerate(
                    (("first", 1, "method-a"), ("second", 2, "method-a"), ("nb", -1, "method-b"))
                )
            ),
        )
        for args in ({}, {"basis": "streams"}):
            answer = await call(sessions, "baseline", metric="steps", **args)
            [valid] = [row for row in answer["summaries"] if row["value"] is not None]
            assert valid["value"] == 3, (args, answer)
            assert "conflicting_values" not in valid["reason_codes"], (args, valid)
        return
    half = timedelta(hours=12)
    records = []
    for n in range(15):
        start = T0 - timedelta(days=n)
        records += [
            _method(steps(f"a-{n}", 700, start, start + half), "method-a"),
            _method(steps(f"b-{n}", 701, start + half, start + 2 * half), "method-a"),
        ]
    await store(sessions, "steps", *records)
    before = await _support(sessions)
    assert before == {basis: (1401, 14, True) for basis in before}, before
    previous = T0 - timedelta(days=1)
    await store(
        sessions, "steps", _method(steps("minus", -1, previous, previous + HOUR), "method-b")
    )
    after = await _support(sessions)
    assert after == before, after
    scientific = await call(sessions, "baseline", metric="steps", lookback_days=14)
    [today] = [row for row in scientific["summaries"] if row["value"] == 1401]
    assert "definition_or_method_break" in today["reason_codes"], today


def _method(record, method):
    record["steps"]["measurementMethod"] = method
    return record


async def _support(sessions):
    found = {}
    for args in ({}, {"basis": "streams"}, {"basis": "selected"}):
        answer = await call(sessions, "baseline", metric="steps", lookback_days=14, **args)
        [row] = [row for row in answer["summaries"] if row["value"] == 1401]
        found[args.get("basis", "default")] = (row["value"], row["support_days"], row["eligible"])
    return found


async def check_one_sleep_transfer(sessions, monkeypatch):
    """One Apple projection: the selected sleep read transfers its paid stage/summary
    group once (one listed 10,800 s with its proof), never a second recovery read."""
    from app.services.providers import apple_sleep
    from support.daily_validity_sleep import add_projections, apple_settings, projection

    await add_projections(
        sessions,
        [
            projection(
                "x",
                T0 + HOUR,
                T0 + 4 * HOUR,
                source_record_id="hae:x:night",
                duration_seconds=10800,
            )
        ],
        False,
    )
    settings = apple_settings()
    query = {"action": "sleep", "basis": "selected"}
    await read(sessions, settings, **query)
    original = apple_sleep._paid_groups
    calls = []

    async def forwarded(*args, **kwargs):
        groups = await original(*args, **kwargs)
        calls.append([group for group in groups])
        return groups

    monkeypatch.setattr(apple_sleep, "_paid_groups", forwarded)
    answer = await read(sessions, settings, **query)
    [listed] = answer["summaries"]
    assert (listed["state"], listed["total_seconds"]) == ("listed", 10800), listed
    assert listed["total_evidence"]["count"] == 1
    assert len(calls) == 1, f"{len(calls)} paid stage/summary transfers"


async def check_baseline_without_timeline(sessions, monkeypatch):
    """A baseline reads sleep totals only: zero timeline work on every basis (14,400 s),
    while a real timed stage still renders the sleep action's timeline."""
    from app.services.interpretation import sleep_timeline

    await store(sessions, "sleep", night("n", timedelta(0), 4 * HOUR))
    for args in BASES:
        assert values(await call(sessions, "baseline", metric="sleep_seconds", **args))
    work = []
    accumulator = sleep_timeline.SleepTimelineAccumulator
    original_add, original_result = accumulator.add, accumulator.result

    def add(self, *args, **kwargs):
        work.append("add")
        return original_add(self, *args, **kwargs)

    def result(self, *args, **kwargs):
        work.append("result")
        return original_result(self, *args, **kwargs)

    monkeypatch.setattr(accumulator, "add", add)
    monkeypatch.setattr(accumulator, "result", result)
    for args in BASES:
        answer = await call(sessions, "baseline", metric="sleep_seconds", **args)
        assert values(answer) == [14400], (args, answer)
    assert work == [], work


# §6 · intraday statistics come from the sealed slice only -------------------------------

INTRADAY_CASES = (
    "hour",
    "continuation",
    "unoffered",
    "span",
    "operand",
    "diagnostic",
    "pulse",
    "pulse-value",
)


def _intraday_change(case):
    """The book a seal hands out, with one sealed intraday part removed or changed."""

    def change(book):
        intraday = [k for k in book.reductions if k[1] == "intraday"]
        assert intraday, list(book.reductions)
        if case in {"hour", "continuation"}:
            return replace(
                book, reductions={k: v for k, v in book.reductions.items() if k not in intraday}
            )
        key = intraday[0]
        reduction = book.reductions[key]
        if case == "diagnostic":
            [term] = reduction.diagnostics
            changed = replace(term, reasons=())
            return replace(
                book,
                reductions={**book.reductions, key: replace(reduction, diagnostics=(changed,))},
            )
        [term] = reduction.members
        if case == "span":
            start, end = term.clipped
            changed = replace(term, clipped=(start, end - timedelta(minutes=30)))
        else:
            changed = replace(term, details={**term.details, "rate": term.details["rate"] * 2})
        return replace(
            book, reductions={**book.reductions, key: replace(reduction, members=(changed,))}
        )

    return change


async def check_intraday_slice_required(sessions, case):
    """One sealed hour of 20 steps: one sample, 3,600 s supported, mean 20/3600, evidence
    20. Removing the sealed intraday slices at the seal's return refuses the read (a
    promised slice missing at the handoff is never treated as empty; a continuation is
    stale), and so does changing a sealed span, a member's exact rate or a diagnostic
    after sealing: cells, samples and evidence are activated from the seal alone."""
    from app.services.readers import daily_admission

    if case.startswith("pulse"):
        await _check_pulse_slice(sessions, case)
        return
    await store(sessions, "steps", steps("hour", 20, T0, T0 + HOUR))
    if case == "continuation":
        await store(sessions, "steps", steps("phone", 7, T0 + 2 * HOUR, T0 + 3 * HOUR, PHONE))
    if case == "diagnostic":
        await store(sessions, "steps", steps("rejected", -1, T0 + 4 * HOUR, T0 + 5 * HOUR))
    limit = 1 if case == "continuation" else 10
    intact = await call(sessions, "intraday", data_type="steps", limit=limit)
    [first, *_] = intact["summaries"]
    if case == "hour":
        assert (first["statistics"]["count"], first["supported_seconds"]) == (1, 3600), first
        assert (first["gap_seconds"], first["conflict_seconds"]) == (82800, 0), first
        assert first["time_weighted_mean"] == 20 / 3600, first
        assert [row["value"] for row in first["evidence"]] == [20], first
    if case == "continuation":
        assert intact["next_cursor"], intact
    original = daily_admission.AdmissionBuilder.seal
    offer = daily_admission.AdmissionBuilder.offer
    changed = []

    def sealed(self):
        book = original(self)
        changed.append(True)
        return _intraday_change(case)(book)

    def unoffered(self, key, term):
        # The producer's term never reaches the builder: the seal and its record agree
        # with each other, and only the independently registered offers know it is due.
        if key.time_basis == "physical_seconds":
            changed.append(True)
            return None
        return offer(self, key, term)

    with pytest.MonkeyPatch.context() as patch:
        if case == "unoffered":
            patch.setattr(daily_admission.AdmissionBuilder, "offer", unoffered)
        else:
            patch.setattr(daily_admission.AdmissionBuilder, "seal", sealed)
        answer = await call(sessions, "intraday", data_type="steps", limit=limit)
        if case == "continuation":
            again = await call(
                sessions, "intraday", data_type="steps", limit=limit, cursor=intact["next_cursor"]
            )
            assert again.get("code") == "stale_cursor", again
    assert changed
    drift(answer, case)
    assert await call(sessions, "intraday", data_type="steps", limit=limit) == intact


# §7 · the daily transfer is a bijection with independent productions -------------------

TRANSFER_CASES = (
    "together",
    "stream-99",
    "count-17",
    "session-42",
    "appended-group",
    "dropped-group",
    "reordered-groups",
    "loser-stream",
    "loser-alternative",
    "reason",
    "manual",
    "role",
    "proof-prefix",
)
# Changes at a handoff of the read itself, storage untouched.
HANDOFF_CASES = (
    "items-full",
    "items-spelling",
    "items-summary",
    "count-vector",
    "missing-day-count",
    "missing-stream-count",
    "omitted-evidence",
    "late-day",
    "clean-retry",
    "described-facts",
)
FORGED = ('"value": 99', '"count": 17', '"value": 42', '"value": 57', '"value": 71')


def _transfer_change(case):
    def change(result):
        groups = result["streams"]
        cell = result["selected"]["resting_bpm"]
        [rest_group] = [
            g
            for g in groups
            if g["metric"] == "resting_bpm" and g.get("provider", "GOOGLE") == "GOOGLE"
        ]
        if case in {"together", "stream-99"}:
            assert rest_group["value"] == 61
            rest_group["value"] = 99
        if case in {"together", "count-17"}:
            assert cell["evidence"]["count"] == 1
            cell["evidence"]["count"] = 17
        if case in {"together", "session-42"}:
            assert result["sleep"]["sessions"][0]["value"] == 14400
            result["sleep"]["sessions"][0]["value"] = 42
        if case == "appended-group":
            groups.append(deepcopy(rest_group))
        elif case == "dropped-group":
            groups.remove(rest_group)
        elif case == "reordered-groups":
            assert len(groups) >= 2
            groups.reverse()
        elif case == "loser-stream":
            [apple] = [g for g in groups if g.get("provider") == "APPLE"]
            apple["value"] = 57
        elif case == "loser-alternative":
            cell["alternatives"][0]["value"] = 57
        elif case == "reason":
            rest_group["uncertainties"] = [*rest_group["uncertainties"], "source_unknown"]
        elif case == "manual":
            assert result["manual_profile"], result["manual_profile"]
            result["manual_profile"][0]["value"] = 71
        elif case == "role":
            [session] = result["sleep"]["sessions"]
            assert session["role"] == "main", session
            session["role"] = "additional"
        elif case == "proof-prefix":
            [identifier] = cell["evidence"]["ids"]
            cell["evidence"]["ids"] = [identifier[:-1] + ("0" if identifier[-1] != "0" else "1")]

    return change


def _assert_withheld(reply, case, query=None):
    from app.services.umay.health_transfer import describe_result

    text = dumps(reply) + dumps(describe_result(query or {"action": "daily"}, reply, True))
    for forged in FORGED:
        assert forged not in text, (case, forged)


async def check_daily_transfer_is_bijective(sessions, case):
    """Umay's daily transfer sends a day as current only when its whole decision (stream
    values, reasons, losers, selected evidence, sleep sessions and roles, proofs, manual
    entries, group order and cardinality) equals this request's independent production; a
    stored card changed in any of those parts is delivered stale with no value, count or
    proof, in the reply or its receipt."""
    from derived_records import manual

    from support.daily_validity_sleep import apple_settings

    settings = apple_settings()
    await store(sessions, REST, rest())
    await store(sessions, "sleep", night("n", timedelta(0), 4 * HOUR))
    if case in {"loser-stream", "loser-alternative"}:
        await apple58(sessions)
    if case == "manual":
        await manual(sessions, Decimal("70.5"))
    warm = await read(sessions, settings, action="daily")
    [card] = warm["derived"]["days"]
    assert card["state"] == "current", card
    await _forge_cached_result(sessions, _transfer_change(case))
    reply = await read(sessions, settings, action="daily")
    [card] = reply["derived"]["days"]
    assert card["state"] == "stale" and card.get("result") is None, (case, card)
    assert card["reason_codes"] == ["inputs_changed_retry"], card
    _assert_withheld(reply, case, {**QUERY_D, "action": "daily"})


async def _ninety_nights(sessions):
    """Ninety one-minute nights beside the rest record: the reply moves to summary detail."""
    await store(
        sessions,
        "sleep",
        *(
            night(f"night-{i:02}", i * timedelta(minutes=1), (i + 1) * timedelta(minutes=1))
            for i in range(90)
        ),
    )


def _summary_counts(reply):
    [card] = reply["derived"]["days"]
    return {
        (row["metric"], row.get("provider", "GOOGLE")): (row["value"], row["observation_count"])
        for row in card["result"]["streams"]
    }


_COUNT_CASES = {"count-vector", "missing-day-count", "missing-stream-count"}


async def check_daily_transfer_handoffs(sessions, case):
    """The same claim changed at the read's own handoffs, storage untouched: the cached
    item as the cache read yields it, the count arm's vector before it is reduced to the
    summary, a body's described facts before the body arrives, a single-day omitted
    reply's retained selection evidence, a late day after earlier buffers filled, and a
    change on the first attempt only (a clean retry)."""
    query = await _handoff_fixture(sessions, case)
    clean = await read(sessions, **query)
    if case in {"items-summary", "count-vector"}:
        assert clean["derived"]["detail"] == "summary", clean["derived"]
        found = _summary_counts(clean)
        assert found[("resting_bpm", "GOOGLE")] == (61.0, 1), found
        assert found[("sleep_seconds", "GOOGLE")] == (5400.0, 90), found
    calls: list[bool] = []
    with pytest.MonkeyPatch.context() as patch:
        decodes = _handoff_patches(case, patch, calls)
        reply = await read(sessions, **query)
    if case == "clean-retry":
        assert calls == [True, True], calls
        assert reply == clean, (reply, clean)
        return
    _assert_handoff(case, reply, clean, calls, decodes)
    _assert_withheld(reply, case, query)


async def _handoff_fixture(sessions, case):
    await store(sessions, REST, rest())
    if case in {"items-summary", *_COUNT_CASES}:
        await _ninety_nights(sessions)
    if case == "omitted-evidence":
        await _omitted_fixture(sessions)
    query = {**QUERY_D, "action": "daily"}
    if case == "late-day":
        await store(sessions, REST, rest("y", 63, DAY - timedelta(days=1)))
        query["start_date"] = str(DAY - timedelta(days=1))
    return query


def _handoff_patches(case, patch, calls):
    """Install the case's handoff change; returns the body decode counter if any."""
    from app.services.interpretation import daily_replay, derived

    if case == "described-facts":
        from support.daily_admission import _BodyDecodes

        original_descriptor = daily_replay.record_descriptor

        def described(plan, current, row):
            # The descriptor row's described version changed before the body arrives.
            found = list(row)
            if len(found) > 6 and found[6] is not None:
                found[7] = "0" * 64
            return original_descriptor(plan, current, tuple(found))

        from app.services.interpretation import daily_transfer

        patch.setattr(daily_replay, "record_descriptor", described)
        patch.setattr(daily_transfer, "record_descriptor", described)
        return _BodyDecodes(patch, rest()["name"])
    if case in _COUNT_CASES:
        # The count arm's own vector (the transfer reads it through ``of``).
        patch.setattr(daily_replay.WindowCounts, "of", _changed_counts(case))
        return None
    original_items = derived.DailyCacheRead.items

    async def items(self, session, **kwargs):
        calls.append(kwargs.get("counts") is not None)
        async for item in original_items(self, session, **kwargs):
            first_only = case == "clean-retry" and len(calls) > 1
            if item.get("result") and item["date"] == str(DAY) and not first_only:
                _transfer_handoff(case, item["result"])
            yield item

    patch.setattr(derived.DailyCacheRead, "items", items)
    return None


def _changed_counts(case):
    from app.services.interpretation import daily_replay

    original_of = daily_replay.WindowCounts.of

    def of(self, day):
        found = dict(original_of(self, day))
        if day != DAY:
            return found
        if case == "missing-day-count":
            return {}
        [key] = [k for k in found if k.metric == "resting_bpm"]
        if case == "count-vector":
            assert found[key] == 1
            found[key] = 17
        else:
            del found[key]
        return found

    return of


def _assert_handoff(case, reply, clean, calls, decodes):
    days = {item["date"]: item for item in reply["derived"]["days"]}
    if case == "omitted-evidence":
        # The clean reply omits even the summary and keeps the single day's selection.
        assert clean["derived"]["detail"] == "omitted", clean["derived"]
        assert clean["days"][0]["selection"]["steps"]["evidence"]["count"] == 320
        [row] = reply["days"]
        assert row["selection"]["steps"]["evidence"] is None, row["selection"]
        assert row["selection"]["steps"]["missing_reason"] == "inputs_changed_retry"
    assert days[str(DAY)]["state"] == "stale", (case, days)
    assert days[str(DAY)].get("result") is None
    if decodes is not None:
        # The count arm compares the described facts before it decodes anything.
        assert [call for call in decodes.calls if call.get("retain_wire_types")] == [], decodes
    if case == "late-day":
        earlier = days[str(DAY - timedelta(days=1))]
        assert earlier["state"] == "current", earlier
        assert calls == [True, True], calls


def _transfer_handoff(case, result):
    """The cached item's claim changed before the transfer reads it."""
    if case == "omitted-evidence":
        cell = result["selected"]["steps"]
        assert cell["evidence"]["count"] == 320, cell
        cell["evidence"] = cell["evidence"] | {"count": 17}
        return
    [group] = [g for g in result["streams"] if g["metric"] == "resting_bpm"]
    if case == "items-spelling":
        # The same number spelled as an integer (storage would normalize it): an equal
        # value is not an equal claim.
        assert group["value"] == 61 and isinstance(group["value"], float), group
        group["value"] = 61
        return
    group["value"] = 99
    result["selected"]["resting_bpm"]["evidence"]["count"] = 17


async def _omitted_fixture(sessions):
    """The existing 320-member single-day fixture: even the summary is omitted."""
    await store(
        sessions,
        "steps",
        *(
            steps(
                f"source-{i}",
                1,
                start=T0 + timedelta(minutes=i),
                source={"platform": "FITBIT", "device": {"displayName": f"Synthetic band {i}"}},
            )
            for i in range(320)
        ),
    )


# §7 · consecutive batches: one answer whatever the batch edges ---------------------------

EDGE_CASES = ("step-midnight", "sleep-wake", "summary-physical", "choice")
PREVIOUS = DAY - timedelta(days=1)


async def _edge_fixture(sessions, case):
    """Two days, each in summary detail (three hundred five-minute step records), with a
    rest summary and a night; then the fact that crosses the edge between them."""
    for day, start in ((PREVIOUS, T0 - 24 * HOUR), (DAY, T0)):
        five = timedelta(minutes=5)
        await store(
            sessions,
            "steps",
            *(
                steps(f"{day}-{i:03}", 3 + i % 4, start + i * five, start + i * five + five)
                for i in range(300)
            ),
        )
        await store(sessions, REST, rest(f"r-{day}", 60 + day.day % 3, day))
    await store(sessions, "sleep", night("early", -20 * HOUR, -17 * HOUR))
    if case == "step-midnight":
        # One input paid on both dates: charged and proven in each batch, decoded once.
        await store(sessions, "steps", steps("midnight", 40, T0 - HOUR / 2, T0 + HOUR / 2))
    elif case == "sleep-wake":
        # Waking on D, starting on the day before: D's alone.
        await store(sessions, "sleep", night("across", -2 * HOUR, 6 * HOUR))
    elif case == "summary-physical":
        await _physical_summary(sessions)
    elif case == "choice":
        await _chosen_nap_on_d(sessions)


async def _physical_summary(sessions):
    """An HRV summary of civil date D whose source starts on D-1 (UTC): paid on both."""
    from sqlalchemy import update

    from app.models.state import RawHealthData

    hrv = "daily-heart-rate-variability"
    record = summary(hrv, "physical", DAY, rmssd=33)
    await store(sessions, hrv, record)
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id == record["name"])
            .values(source_start_time=T0 - 2 * HOUR)
        )


async def _chosen_nap_on_d(sessions):
    """A night and a nap waking on D, the nap chosen as main by the user."""
    from app.services.dashboard_views.selected_build import selected_build_context
    from app.services.dashboard_views.sleep_sessions import SleepChoiceQuery, choose_main_sleep

    await store(
        sessions, "sleep", night("night", HOUR, 4 * HOUR), night("nap", 10 * HOUR, 11 * HOUR)
    )
    async with sessions.begin() as session:
        built = (await selected_build_context().build(session, DAY, "UTC")).sleep
        [nap] = [row for row in built.sessions if row.value == 3600]
        await choose_main_sleep(session, query=SleepChoiceQuery(DAY, "UTC", nap.key, "main"))


def _input_rows(reply):
    return {item["date"]: item["result"]["input_rows"] for item in reply["derived"]["days"]}


async def check_batch_edge(sessions, case):
    """The daily read replays its window in consecutive batches, each within the ledger:
    a batch closes before its inputs would exceed it. With the room forced to one day,
    the two days are two batches, and the answer is byte for byte the one-batch answer,
    whatever crosses the edge (an input paid on both dates, a night waking on D, a
    summary whose source starts the day before, a choice)."""
    from app.services.interpretation import daily_replay

    await _edge_fixture(sessions, case)
    query = {**QUERY_D, "action": "daily", "start_date": str(PREVIOUS)}
    clean = await read(sessions, **query)
    assert clean["derived"]["detail"] == "summary", clean["derived"]
    assert all(item["state"] == "current" for item in clean["derived"]["days"]), clean
    rows = _input_rows(clean)
    batches = []
    original = getattr(daily_replay, "_batches", None)

    def recorded(dates, window):
        found = original(dates, window)
        batches.append(found)
        return found

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_replay, "_batches", recorded, raising=False)
        patch.setattr(daily_replay, "MAX_INPUT_RECORDS", max(rows.values()))
        reply = await read(sessions, **query)
    assert dumps(reply) == dumps(clean), case
    assert batches and batches[0] == [(PREVIOUS,), (DAY,)], batches


async def check_over_budget_day(sessions):
    """A single date whose paid inputs alone exceed the read's ledger keeps the refusal,
    said as what it is: that day is over budget (no result, no retry), its selection
    cells say so, and the other day is answered."""
    from app.services.interpretation import daily_replay

    await _edge_fixture(sessions, "plain")
    query = {**QUERY_D, "action": "daily", "start_date": str(PREVIOUS)}
    clean = await read(sessions, **query)
    rows = _input_rows(clean)
    attempts = []
    original = daily_replay.daily_cache_read

    async def counted(*args, **kwargs):
        # One revision projection per attempt: no retry for a budget refusal.
        attempts.append(True)
        return await original(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_replay, "daily_cache_read", counted)
        patch.setattr(daily_replay, "MAX_INPUT_RECORDS", rows[str(DAY)] - 1)
        reply = await read(sessions, **query)
    days = {item["date"]: item for item in reply["derived"]["days"]}
    assert days[str(DAY)] == {
        "date": str(DAY),
        "state": "stale",
        "result": None,
        "reason_codes": ["input_budget_exceeded"],
    }, days[str(DAY)]
    assert days[str(PREVIOUS)]["state"] == "current", days[str(PREVIOUS)]
    [row] = [row for row in reply["days"] if row["date"] == str(DAY)]
    assert {cell["missing_reason"] for cell in row["selection"].values()} <= {
        "input_budget_exceeded"
    }, row["selection"]
    assert len(attempts) == 1, attempts


async def check_batch_release(sessions):
    """Peak memory is one batch, not the window: on a real archive of six days, with the
    room forced to one day, at most one batch's decoded bodies and one batch's replay
    are alive when a day is delivered and when a batch's replay starts (expired bodies
    go before the next batch's arrive), and no consumed plan keeps its rows or seals;
    with the production room (one batch) every day's bodies are, until the window's
    replay has run."""
    import weakref

    from app.services.interpretation import daily_replay, daily_transfer
    from app.services.umay import codex_health

    days = 6
    for offset in range(days):
        start = T0 - offset * 24 * HOUR
        await store(
            sessions,
            "steps",
            *(
                steps(f"rel{offset}-{i}", 5, start + i * HOUR, start + (i + 1) * HOUR)
                for i in range(8)
            ),
        )
    query = {**QUERY_D, "action": "daily", "start_date": str(DAY - timedelta(days=days - 1))}
    clean = await read(sessions, **query)
    rows = _input_rows(clean)

    class Body(dict):
        pass

    def measured(room):
        bodies, windows, peaks, entries, held = [], [], [], [], []
        decode, replay, add, ready = (
            daily_replay.exact_json_loads,
            daily_transfer.replay_window,
            codex_health._DailyDelivery.add,
            daily_transfer.DailyTransfer._replay,
        )

        async def entered(transfer, batch):
            # Before a batch is replayed: the bodies alive, and what the earlier batches'
            # plans still hold (prefetched rows and seal records).
            entries.append(sum(ref() is not None for ref in bodies))
            held.append(
                sum(
                    len(earlier.plan.prefetch) + len(earlier.plan.seals)
                    for earlier in transfer.batches[: batch.index]
                )
            )
            await ready(transfer, batch)

        def tracked(text, **kwargs):
            found = decode(text, **kwargs)
            if kwargs.get("retain_wire_types") and isinstance(found, dict):
                found = Body(found)
                bodies.append(weakref.ref(found))
            return found

        async def replayed(*args, **kwargs):
            found = await replay(*args, **kwargs)
            windows.append(weakref.ref(found))
            return found

        def added(delivery, item, selection, counts):
            add(delivery, item, selection, counts)
            alive = [ref for ref in bodies if ref() is not None]
            peaks.append((len(alive), sum(ref() is not None for ref in windows)))

        return bodies, windows, peaks, tracked, replayed, added, entered, entries, held

    results = {}
    for name, room in (("production", None), ("one-day", max(rows.values()))):
        bodies, windows, peaks, tracked, replayed, added, entered, entries, held = measured(room)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(daily_replay, "exact_json_loads", tracked)
            patch.setattr(daily_transfer, "replay_window", replayed)
            patch.setattr(codex_health._DailyDelivery, "add", added)
            patch.setattr(daily_transfer.DailyTransfer, "_replay", entered)
            if room is not None:
                patch.setattr(daily_replay, "MAX_INPUT_RECORDS", room)
            reply = await read(sessions, **query)
        assert dumps(reply) == dumps(clean), name
        results[name] = (len(bodies), len(windows), max(peaks), max(entries), max(held))
    # Eight bodies a day; one replay per batch. Before each batch's replay only its own
    # bodies are alive (the expired ones went when its first row arrived), and no earlier
    # plan still holds prefetched rows or seal records.
    assert results["production"] == (48, 1, (48, 1), 48, 0), results
    assert results["one-day"][:2] == (48, days), results
    assert results["one-day"][2] <= (8, 1), results
    assert results["one-day"][3:] == (8, 0), results
    return results


# §1 · the boundary ---------------------------------------------------------------------


async def check_incomplete_handoff_reaches_no_route(sessions, monkeypatch):
    """The real admission handoff replaced by an incomplete one (a completed occurrence
    dropped) never yields a successful daily read on any route."""
    await store(sessions, REST, rest())
    await store(sessions, "steps", steps("hour", 20, T0, T0 + HOUR))
    for args in BASES:
        assert values(await call(sessions, "baseline", metric="resting_bpm", **args))

    def incomplete(window):
        # The request's own completed Google occurrence on D (each route its own metric).
        [occurrence, *_] = sorted(
            o for o in window.completed if o[0] == DAY and o[1].startswith("google.")
        )
        return replace(window, completed=window.completed - {occurrence})

    with handoff(incomplete):
        for action, args in (
            ("baseline", {"metric": "resting_bpm"}),
            ("analyze", {"metric": "resting_bpm", "basis": "streams"}),
            ("relationship", {"metric": "resting_bpm", "other_metric": "steps"}),
            ("sleep", {}),
        ):
            drift(await call(sessions, action, **args), (action, args))


__all__ = [
    "ROUTE_MATRIX",
    "BASES",
    "DEMO_CASES",
    "INTRADAY_CASES",
    "OCCURRENCE_CASES",
    "RIVAL_CASES",
    "SEAL_CASES",
    "CURSOR_CASES",
    "ACCOUNTING_CASES",
    "ACCOUNTING_OPEN",
    "SECOND_BATCH_CASES",
    "check_second_batch_occurrence_is_proven",
    "check_stored_accounting_certifies_nothing",
    "COHERENT_CASES",
    "check_coherent_stored_card",
    "MALFORMED_CASES",
    "check_malformed_card_shape",
    "PLANNING_CASES",
    "check_planning_on_damaged_accounting",
    "check_choice_on_over_limit_night",
    "HANDOFF_CASES",
    "ROLLBACK_CASES",
    "check_rollback_day_agrees_with_live",
    "STORED_CARD_CASES",
    "check_stored_card_is_not_authority",
    "REFUSED_SURFACE_CASES",
    "check_refused_surface_says_budget",
    "TRANSFER_CASES",
    "check_baseline_without_timeline",
    "check_daily_publication_routes",
    "EDGE_CASES",
    "check_batch_edge",
    "check_batch_release",
    "check_daily_transfer_handoffs",
    "check_over_budget_day",
    "check_staged_mask_carries_described_facts",
    "check_daily_transfer_is_bijective",
    "check_demo_sealed_night",
    "check_display_requires_row_links",
    "check_incomplete_handoff_reaches_no_route",
    "check_intraday_slice_required",
    "check_interval_method_support",
    "check_null_winner_is_an_issue",
    "check_one_sleep_transfer",
    "check_paid_rival_projection",
    "check_requested_occurrences",
    "check_scoped_sleep_spend",
    "check_seal_is_complete_both_ways",
]


# §1 · every daily-derived route passes the one gate -------------------------------------

# The literal tested matrix: (surface, action, basis). H's derived actions on every basis
# with selected context, the legacy read without it, intraday, V plain and displayed (and
# V legacy), and Umay's daily transfer in each of its delivery forms (§7).
ROUTE_MATRIX = frozenset(
    {
        ("daily", "full", None),
        ("daily", "summary", None),
        ("daily", "omitted", None),
        *(
            ("interpret", action, basis)
            for action in ("baseline", "analyze", "relationship")
            for basis in (None, "streams", "selected")
        ),
        ("interpret", "sleep", None),
        ("interpret", "sleep", "selected"),
        ("interpret", "intraday", None),
        ("legacy", "baseline", None),
        ("dashboard", "plain", None),
        ("dashboard", "displayed", None),
        ("dashboard", "legacy", None),
    }
)


def deployed_routes() -> frozenset[tuple[str, str, str | None]]:
    """The routes the production definitions dispatch: H's derived actions with each basis
    the query model admits for them, intraday (the only raw action that reads daily
    evidence), the legacy read and V's three modes."""
    from typing import get_args

    from app.services.interpretation import health_interpretation, interpretation_types

    bases = (None, *get_args(interpretation_types.Basis))
    routes = {
        ("interpret", action, basis)
        for action in health_interpretation.DERIVED_ACTIONS
        for basis in bases
        if basis is None
        or action in interpretation_types.BASIS_ACTIONS
        or (action, basis) == ("sleep", "selected")
    }
    routes.add(("interpret", "intraday", None))
    routes.update(("daily", detail, None) for detail in daily_forms())
    routes.update(
        {
            ("legacy", "baseline", None),
            ("dashboard", "plain", None),
            ("dashboard", "displayed", None),
            ("dashboard", "legacy", None),
        }
    )
    return frozenset(routes)


def daily_forms() -> frozenset[str]:
    """The delivery forms Umay's daily read dispatches (``_DailyDelivery`` and its card),
    read from the production source."""
    import ast
    from pathlib import Path

    from app.services.umay import codex_health

    tree = ast.parse(Path(codex_health.__file__).read_text())
    return frozenset(
        value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
        and key.value == "detail"
        and isinstance(value, ast.Constant)
    )


async def _daily_route(form, engine, around=None):
    """Umay's daily read in one delivery form, on a fresh archive of its own (the same
    engine as the route test's). ``around(sessions)``: a context entered on that archive
    after seeding, around the read alone."""
    from support.fresh_archive import fresh_archive

    async with fresh_archive(postgres=engine == "postgresql") as sessions:
        await store(sessions, REST, rest())
        if form == "summary":
            await _ninety_nights(sessions)
        if form == "omitted":
            await _omitted_fixture(sessions)
        with around(sessions) if around else nullcontext():
            answer = await read(sessions, None, action="daily")
        return answer | {"form": form}


async def _route_answer(sessions, route, claim, around=None):
    """One route's public answer: H through Umay's reader (or without context), V direct.
    ``around`` reaches a daily form's own archive (see ``_daily_route``)."""
    from app.services.interpretation import dashboard_baseline

    surface, action, basis = route
    if surface == "daily":
        return await _daily_route(action, sessions.kw["bind"].dialect.name, around)
    if surface == "interpret":
        args = {"basis": basis} if basis else {}
        if action == "intraday":
            args["data_type"] = "steps"
        elif action != "sleep":
            args["metric"] = "steps"
            if action == "relationship":
                args["other_metric"] = "resting_bpm"
        return await call(sessions, action, **args)
    if surface == "legacy":
        from app.services.interpretation.archive_query import ArchiveQuery
        from app.services.interpretation.health_interpretation import interpret

        await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", account_inputs=False)
        query = ArchiveQuery.model_validate({"action": action, "metric": "steps", **QUERY_D})
        async with sessions() as session:
            return await interpret(session, query)
    context, displayed = claim
    if action == "legacy":
        # The standalone legacy build contract runs outside the read snapshot.
        await dashboard_baseline.prepare_baseline(sessions, DAY, "UTC", account_inputs=False)
    positions: dict = {}
    async with sessions() as session:
        answer = await dashboard_baseline.dashboard_baseline(
            session,
            DAY,
            "UTC",
            context=None if action == "legacy" else context,
            displayed=displayed if action == "displayed" else None,
            row_indices=positions,
        )
    return answer | {"positions": positions}


def _daily_refused(answer) -> bool:
    """Every day stale, no result, and no selection value, count or proof of the cache."""
    derived = answer["derived"]
    cells = [cell for row in answer["days"] for cell in row.get("selection", {}).values()]
    return (
        derived["detail"] == "full"
        and all(day["state"] == "stale" and day["result"] is None for day in derived["days"])
        and all(cell["evidence"] is None for cell in cells)
        and all(cell["missing_reason"] == "inputs_changed_retry" for cell in cells)
    )


def _daily_intact(answer) -> bool:
    derived = answer["derived"]
    days = derived["days"]
    return derived["detail"] == answer["form"] and all(day["state"] == "current" for day in days)


def _refused_route(route, answer) -> bool:
    if route[0] == "daily":
        return _daily_refused(answer)
    if route[0] == "dashboard":
        return (answer["state"], answer["rows"], answer["positions"]) == ("refused", [], {})
    return answer.get("code") in {"inputs_changed_retry", "stale_cursor"} and not any(
        name in answer for name in ("summaries", "next_cursor", "selected_interpretation")
    )


async def route_failures(sessions, monkeypatch) -> list[str]:
    """Every deployed route, intact then with the gate failing with its typed mismatch:
    the intact route answers, the failing one refuses whole (no rows, indices, cursor or
    selection). Returns every route that escapes, and any route outside the matrix."""
    from app.services.interpretation import daily_publication, interpretation_series
    from app.services.readers import daily_admission

    failures = [f"unlisted route {route}" for route in deployed_routes() - ROUTE_MATRIX]
    failures += [f"untested route {route}" for route in ROUTE_MATRIX - deployed_routes()]
    await store(sessions, "steps", steps("hour", 20, T0, T0 + HOUR))
    await store(sessions, REST, rest())
    await store(sessions, "sleep", night("n", timedelta(0), 3 * HOUR))
    claim = await _displayed_claim(sessions, "steps")
    original = daily_publication.publish

    def failing(*args, **kwargs):
        original(*args, **kwargs)
        raise daily_publication.PublicationMismatch("route_control")

    def failing_seal(book, record):
        raise daily_admission.InconsistentBook("route_control")

    def failing_day(*args, **kwargs):
        raise daily_publication.PublicationMismatch("route_control")

    for route in sorted(deployed_routes(), key=repr):
        intact = await _route_answer(sessions, route, claim)
        daily = route[0] == "daily"
        if (
            _refused_route(route, intact)
            or intact.get("code")
            or (daily and not _daily_intact(intact))
        ):
            failures.append(f"{route} does not answer intact: {str(intact)[:200]}")
            continue
        for control in ("seal", "day") if daily else ("seal",):
            with pytest.MonkeyPatch.context() as patch:
                if control == "seal":
                    patch.setattr(interpretation_series, "publish", failing)
                    patch.setattr(daily_admission, "check_sealed", failing_seal)
                else:
                    patch.setattr(daily_publication, "transfer_day", failing_day, raising=False)
                try:
                    answer = await _route_answer(sessions, route, claim)
                except ValueError as error:
                    failures.append(f"{route} raised past a failing gate: {error!r}")
                    continue
            if not _refused_route(route, answer):
                failures.append(f"{route} answered past a failing gate: {str(answer)[:200]}")
    return failures


async def check_daily_publication_routes(sessions, monkeypatch, case):
    """The structural boundary. ``intact``: every deployed route is in the literal matrix
    and none answers past a failing gate. ``dummy-route``: an added route is unclassified.
    ``bypass-sink``: H's verified exit redirected around the gate is caught."""
    from app.services.interpretation import health_interpretation

    if case == "dummy-route":
        monkeypatch.setattr(
            health_interpretation,
            "DERIVED_ACTIONS",
            health_interpretation.DERIVED_ACTIONS | {"dummy"},
        )
        assert any("unlisted route" in failure for failure in await route_failures_static())
        return
    if case == "bypass-daily":
        # The daily transfer's stale sink redirected around the gate in memory: a day the
        # gate refuses would leave with its cached result.
        from app.services.umay import codex_health

        monkeypatch.setattr(codex_health, "_stale", lambda item: item)
        failures = await route_failures(sessions, monkeypatch)
        assert any(
            "past a failing gate" in failure and "'daily'" in failure for failure in failures
        ), failures
        return
    if case == "bypass-sink":
        # H's success sink redirected around the gate in memory: the real derived answer
        # still runs (and its gate call with it), but a refusal is replaced by a page.
        from app.services.interpretation.interpretation_inputs import BudgetError

        original = health_interpretation._derived_answer

        async def around(read):
            try:
                return await original(read)
            except BudgetError:
                binding = health_interpretation.CursorBinding("bypass", read.evidence)
                return health_interpretation._interpretation_page(read.query, [], [], binding, None)

        monkeypatch.setattr(health_interpretation, "_derived_answer", around)
        failures = await route_failures(sessions, monkeypatch)
        assert any("answered past a failing gate" in failure for failure in failures), failures
        return
    failures = static_route_failures() + await route_failures(sessions, monkeypatch)
    assert not failures, "\n".join(failures)


async def route_failures_static() -> list[str]:
    return [f"unlisted route {route}" for route in deployed_routes() - ROUTE_MATRIX] + [
        f"untested route {route}" for route in ROUTE_MATRIX - deployed_routes()
    ]


def static_route_failures() -> list[str]:
    """Production source: the replay is consumed only where the gate publishes it, only
    the gate constructs a publication, H's derived exits leave through ``release`` and V
    hands out row positions only after it."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "app"
    failures = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text()
        tree = ast.parse(source)
        # Another module's own ``Publication`` (e.g. a plugin metric release) is not ours.
        gate_type = "daily_publication" in source
        relative = str(path.relative_to(root.parent))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
            names = {_called(node) for node in calls}
            if names & {"replay_window", "replay_current"} and function.name not in {
                "replay_window",
                "replay_current",
            }:
                if not names & {"publish", "check_window"}:
                    failures.append(f"{relative}:{function.name} consumes a replay unpublished")
            if relative.endswith("codex_health.py") and function.name == "_stream_daily":
                failures += _daily_sink_failures(relative, calls)
            if (
                gate_type
                and "Publication" in names
                and not relative.endswith("daily_publication.py")
            ):
                failures.append(f"{relative}:{function.name} constructs a publication")
            if relative.endswith("health_interpretation.py") and function.name == "_derived_answer":
                for node in calls:
                    if _called(node) == "_interpretation_page" and not _released(function, node):
                        failures.append(f"{relative}:_derived_answer exits around release")
            if relative.endswith("dashboard_baseline.py") and function.name == "dashboard_baseline":
                lines = {_called(node): node.lineno for node in calls}
                if not lines.get("release", 10**9) < lines.get("update", -1):
                    failures.append(f"{relative}:dashboard_baseline hands out rows unreleased")
    return failures


def _daily_sink_failures(relative, calls) -> list[str]:
    """Umay's daily sink: every day reaches the delivery only after the transfer's gate,
    and what leaves is the gate's own verified result (``wire``) or a stale item."""
    lines = {}
    for node in calls:
        lines.setdefault(_called(node), node.lineno)
    failures = []
    if not lines.get("publish", 10**9) < lines.get("add", -1):
        failures.append(f"{relative}:_stream_daily delivers before the gate")
    if "wire" not in lines or "_stale" not in lines:
        failures.append(f"{relative}:_stream_daily delivers an unverified card")
    return failures


def _called(node) -> str:
    import ast

    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _released(function, call) -> bool:
    import ast

    return any(
        isinstance(node, ast.Call) and _called(node) == "release" and call in node.args
        for node in ast.walk(function)
    )


# §8 · public snapshot isolation -----------------------------------------------------------

ISOLATION_SURFACES = ("interpret", "daily", "dashboard-plain", "dashboard-displayed")


async def _isolated_answer(sessions, surface, claim):
    """One public read of the resting value on D: (value, the answer)."""
    from app.services.interpretation import dashboard_baseline
    from support.daily_validity_sleep import apple_settings

    if surface == "interpret":
        answer = await read(sessions, None, action="baseline", metric="resting_bpm")
        values = [row["value"] for row in answer.get("summaries", [])]
        return (values[0] if values else answer.get("code")), answer
    if surface == "daily":
        answer = await read(sessions, None, action="daily")
        [card] = answer["derived"]["days"]
        if card["state"] != "current":
            return card["state"], answer
        [group] = [g for g in card["result"]["streams"] if g["metric"] == "resting_bpm"]
        return group["value"], answer
    context, displayed = claim
    positions: dict = {}
    async with sessions() as session:
        answer = await dashboard_baseline.dashboard_baseline(
            session,
            DAY,
            "UTC",
            context=context,
            displayed=displayed if surface == "dashboard-displayed" else None,
            row_indices=positions,
        )
    if answer["state"] != "ready":
        return answer["refusal"], answer
    rows = [row for row in answer["rows"] if row["metric"] == "resting_bpm"]
    _ = apple_settings
    return (rows[0]["value"] if rows else None), answer


@contextmanager
def _interposed(sessions, when, write, observed):
    """Commit ``write`` on its own connection at a public read's isolation boundary:
    ``before``: right after the read set its transaction (no snapshot yet); ``after``:
    right after its first snapshot-taking statement (the cache's revision read) returned.
    Records the read's isolation, backend PID and first snapshot-taking statement."""
    from sqlalchemy import event as sql_event

    from app.models import identity_queries
    from app.services.interpretation import daily_replay, dashboard_baseline
    from app.services.umay import codex_health

    engine = sessions.kw["bind"].sync_engine
    postgres = engine.dialect.name == "postgresql"
    original, cache_read = identity_queries.plan_each_query, daily_replay.daily_cache_read
    state = {"armed": False, "done": False}

    async def hooked(session):
        await original(session)
        if state["armed"] or state["done"]:
            return
        state["armed"] = True
        observed.append(("order", "transaction set"))
        if postgres:
            isolation = (await session.execute(text("SHOW transaction_isolation"))).scalar()
            observed.append(("isolation", isolation))
        if when == "before":
            state["done"] = True
            observed.append(("committed", await write()))

    async def cached(session, *args, **kwargs):
        found = await cache_read(session, *args, **kwargs)
        if when == "after" and state["armed"] and not state["done"]:
            state["done"] = True
            if postgres:
                pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar()
                observed.append(("pid", pid))
            observed.append(("committed", await write()))
        return found

    def first_statement(conn, cursor, statement, params, context, many):
        if state["armed"] and not any(entry[0] == "first" for entry in observed):
            if not statement.lstrip().upper().startswith(("SET ", "SHOW ", "SAVEPOINT", "RELEASE")):
                observed.append(("first", " ".join(statement.split()[:4])))

    with pytest.MonkeyPatch.context() as patch:
        for module in (codex_health, dashboard_baseline):
            patch.setattr(module, "plan_each_query", hooked)
        patch.setattr(daily_replay, "daily_cache_read", cached)
        sql_event.listen(engine, "before_cursor_execute", first_statement)
        try:
            yield
        finally:
            sql_event.remove(engine, "before_cursor_execute", first_statement)


async def check_pg_public_snapshot_isolation(sessions, surface):
    """The public readers own one REPEATABLE READ snapshot: a same-size committed change
    (61 -> 62) after preparation and before the snapshot invalidates the old claims (a
    daily transfer may retry coherently); a change (62 -> 63) after the snapshot was
    taken leaves the entire old answer (62, its witnesses included), then a fresh read
    answers 63. The writer's commit is read back independently (``_mvcc_write``)."""
    from support.daily_admission import _mvcc_write

    assert sessions.kw["bind"].dialect.name == "postgresql"
    assert await _mvcc_write(sessions, "same-size", 61)
    claim = await _displayed_claim(sessions, "resting_bpm")
    value, _ = await _isolated_answer(sessions, surface, claim)
    assert value == 61, (surface, value)

    def to(version):
        return lambda: _mvcc_write(sessions, "same-size", version)

    observed: list = []
    with _interposed(sessions, "before", to(62), observed):
        value, answer = await _isolated_answer(sessions, surface, claim)
    assert ("committed", True) in observed, observed
    assert ("isolation", "repeatable read") in observed, observed
    if surface == "daily":
        # One coherent retry in a new snapshot: the new value or a stale day, never a mix.
        assert value in (62, "stale"), (value, answer)
    else:
        assert value == "inputs_changed_retry", (surface, value, answer)
    claim = await _displayed_claim(sessions, "resting_bpm")
    value, old = await _isolated_answer(sessions, surface, claim)
    assert value == 62, (surface, value, old)
    observed.clear()
    with _interposed(sessions, "after", to(63), observed):
        value, answer = await _isolated_answer(sessions, surface, claim)
    kinds = [entry[0] for entry in observed]
    assert kinds.count("pid") == 1 and ("committed", True) in observed, observed
    assert ("isolation", "repeatable read") in observed and "first" in kinds, observed
    # The entire old answer, witnesses included: equal to the read just before the commit.
    assert value == 62 and answer == old, (surface, value, answer, old)
    claim = await _displayed_claim(sessions, "resting_bpm")
    value, _ = await _isolated_answer(sessions, surface, claim)
    assert value == 63, (surface, value)


async def check_public_snapshot_order(sessions, surface):
    """SQLite twin (one shared connection: no second snapshot to race): the read sets its
    transaction before its first snapshot-taking statement, and a change committed after
    its preparation and before that statement refuses the old claims (a daily transfer
    may retry coherently)."""
    from app.services.umay import codex_health
    from support.daily_admission import _mvcc_write

    assert await _mvcc_write(sessions, "same-size", 61)
    claim = await _displayed_claim(sessions, "resting_bpm")
    observed: list = []

    async def nothing():
        return True

    with _interposed(sessions, "before", nothing, observed):
        value, _ = await _isolated_answer(sessions, surface, claim)
    assert value == 61, (surface, value)
    order = [entry[0] for entry in observed if entry[0] != "isolation"]
    assert order[:3] == ["order", "committed", "first"], observed
    build = codex_health.build_range

    async def prepared_then_changed(*args, **kwargs):
        built = await build(*args, **kwargs)
        assert await _mvcc_write(sessions, "same-size", 62)
        return built

    with pytest.MonkeyPatch.context() as patch:
        if surface.startswith("dashboard"):
            assert await _mvcc_write(sessions, "same-size", 62)
        else:
            patch.setattr(codex_health, "build_range", prepared_then_changed)
        value, answer = await _isolated_answer(sessions, surface, claim)
    if surface == "daily":
        assert value in (62, "stale"), (value, answer)
    else:
        assert value == "inputs_changed_retry", (surface, value, answer)


# §2 · the transfer mask carries the described facts --------------------------------------

MASK_CASES = ("intact", "kind", "version", "eligibility")


async def check_transfer_mask_carries_described_facts(sessions, monkeypatch, case):
    """The descriptor statement describes each paid raw input's kind, version and
    eligibility; the transfer returns its body only where all three (and its byte cost)
    still hold. A fact changed between the descriptor and the transfer withholds the
    text: zero returned bodies and zero decodes for that ID, and the load refuses."""
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import daily_replay
    from app.services.interpretation.derived import build_range
    from app.services.interpretation.interpretation_inputs import BudgetError
    from support.daily_admission import _BodyDecodes

    record = rest()
    await store(sessions, REST, record)
    context = selected_build_context()
    await build_range(sessions, DAY, DAY, "UTC", context=context, account_inputs=True)
    original = daily_replay.check_descriptors
    changed = []

    async def described(session, plan):
        await original(session, plan)
        [identity] = [key for key in plan.facts if key[0] == "raw_health_data"]
        kind, version, eligible = plan.facts[identity]
        assert (kind, eligible) == (REST, True) and len(version) == 64
        if case == "kind":
            plan.facts[identity] = ("steps", version, eligible)
        elif case == "version":
            plan.facts[identity] = (kind, "0" * 64, eligible)
        elif case == "eligibility":
            plan.facts[identity] = (kind, version, False)
        changed.append(identity)

    monkeypatch.setattr(daily_replay, "check_descriptors", described)
    decodes = _BodyDecodes(monkeypatch, record["name"])
    async with sessions() as session:
        plan = await daily_replay.plan_window(session, (DAY,), "UTC", context=context)
        if case == "intact":
            await daily_replay.load_paid(session, plan)
            assert len(plan.documents) == 1 and len(decodes.calls) == 1
            return
        with pytest.raises(BudgetError, match="inputs_changed_retry"):
            await daily_replay.load_paid(session, plan)
    assert changed and decodes.calls == [] and changed[0] not in plan.documents


async def check_staged_mask_carries_described_facts(sessions, monkeypatch, case):
    """The exceptional staging's transfer (midnight-rollback dates) masks like the
    window's: its one descriptor statement describes each Google sleep input's kind,
    version and eligibility beside its cost, and the staged transfer returns a body only
    where all of them still hold. A changed fact withholds the text: no decode, refusal."""
    from app.services.dashboard_views import selected_build
    from app.services.interpretation import daily_replay
    from app.services.interpretation.interpretation_inputs import BudgetError
    from support.daily_admission import _BodyDecodes

    record = night("staged", timedelta(0), 3 * HOUR)
    await store(sessions, "sleep", record)
    ranges = {DAY: ((T0, T0 + 24 * HOUR),)}
    decodes = _BodyDecodes(monkeypatch, record["name"])
    async with sessions() as session:
        found, facts = await selected_build._staged_google(session, ranges)
        [(table, identifier, cost)] = found[DAY]
        kind, version, eligible = facts[str(identifier)]
        assert (kind, eligible) == ("sleep", True) and len(version) == 64
        changed = {
            "intact": (kind, version, eligible),
            "kind": ("steps", version, eligible),
            "version": (kind, "0" * 64, eligible),
            "eligibility": (kind, version, False),
        }[case]
        staging = daily_replay._Staging("UTC", (100, 1 << 20), {})
        rows = ((table, identifier, cost, ("google.sleep_seconds",)),)
        if case == "intact":
            paid = await staging.load(session, {DAY: rows}, {str(identifier): changed})
            assert paid.document(identifier) and len(decodes.calls) == 1
            return
        with pytest.raises(BudgetError, match="inputs_changed_retry"):
            await staging.load(session, {DAY: rows}, {str(identifier): changed})
    assert decodes.calls == [] and not staging.documents


async def check_refused_metric_without_winner_keeps_parent_bytes(sessions):
    """A refused metric without a winner: the cached cell says ``input_budget_exceeded``,
    the replay's outward cell ``no_selected_measurement``; the gate compares them under
    the producer's own refusal rule, and the public answer keeps the parent's bytes. The
    digest was captured on an export of the fixed parent (never this tree)."""
    import hashlib
    import json

    from test_interpretation_actions import (
        RESTING_QUERY,
        YESTERDAY,
        source_order,
        store_direct_resting,
        store_resting,
    )

    from app.services.umay.codex_health import read_health

    await store_resting(sessions, (2, 0))
    await store_direct_resting(sessions, [YESTERDAY], padding=17 * 1024 * 1024)
    settings = source_order("EXAMPLE_SENSOR,GARMIN,FITBIT")
    day = str(YESTERDAY)
    query = RESTING_QUERY | {"action": "baseline", "start_date": day, "end_date": day}
    answer = await read_health(sessions, query | {"lookback_days": 14}, settings=settings)
    cells = answer["selected_interpretation"]["cells"]
    assert cells == [
        {"date": day, "metric": "resting_bpm", "missing_reason": "input_budget_exceeded"}
    ]
    body = json.dumps(answer, sort_keys=True, default=str).encode()
    parent = "45f9a181a62bc3b8a654d2b159e85a1f6e2dd17e3ef4d67b76358b671e0058a3"
    assert hashlib.sha256(body).hexdigest() == parent


CURSOR_CASES = ("new-input", "same-size", "unchanged", "outside")


async def check_narrowed_relationship_cursor_expires_on_an_unselected_input(
    sessions, case="new-input"
):
    """A default relationship read narrowed to its own ends (spo2) no longer pays the
    unrelated steps, but its cursor still binds them separately (the unrelated cached
    accounting and the revision of each date that holds it): a new unrelated steps input
    expires the cursor, and so does a correction of the unrelated input in place with the
    same byte size (50 to 51). An unchanged archive resumes it with the same query hash
    and the next offset, a fresh first page gives the same cursor, and a change outside
    the window leaves it valid."""
    import base64
    import json

    from derived_records import summary as daily

    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        *(
            daily(kind, f"o{n}", day=DAY - timedelta(days=n), averagePercentage=95 + n % 3)
            for n in range(4)
        ),
    )
    await store(sessions, "steps", steps("unrelated", 50, T0, T0 + HOUR))
    args = dict(metric="spo2", other_metric="spo2", lags=[0, 1], limit=1, lookback_days=14)
    page = await call(sessions, "relationship", **args)
    cursor = page["next_cursor"]
    assert cursor, page
    resumed = await call(sessions, "relationship", cursor=cursor, **args)
    assert resumed["summary_offset"] == 1, resumed
    query_hash = json.loads(base64.urlsafe_b64decode(cursor))[1]
    if resumed.get("next_cursor"):
        assert json.loads(base64.urlsafe_b64decode(resumed["next_cursor"]))[1] == query_hash
    if case == "new-input":
        await store(sessions, "steps", steps("unrelated-later", 70, T0 + 2 * HOUR, T0 + 3 * HOUR))
    elif case == "same-size":
        # The same record corrected in place: one more step, the same 272-byte charge.
        await store(sessions, "steps", steps("unrelated", 51, T0, T0 + HOUR))
    elif case == "outside":
        far = T0 - timedelta(days=400)
        await store(sessions, "steps", steps("far-away", 70, far, far + HOUR))
    again = await call(sessions, "relationship", cursor=cursor, **args)
    if case in {"new-input", "same-size"}:
        assert again.get("code") == "stale_cursor", (case, again)
        return
    assert again.get("summary_offset") == 1, (case, again)
    fresh = await call(sessions, "relationship", **args)
    assert fresh["next_cursor"] == cursor, (case, fresh)


async def _check_pulse_slice(sessions, case):
    """Pulse samples one minute apart: two observations interpolated over the minute
    between them. Removing the sealed intraday slices, or changing one sealed sample's
    value after sealing, refuses the read; nothing is observed or interpolated from the
    pre-seal candidates."""
    from derived_records import point

    from app.services.readers import daily_admission

    def sample(i, value):
        at = (T0 + timedelta(seconds=60 * i)).isoformat()
        return point(
            "heart-rate", f"s{i}", {"sampleTime": {"physicalTime": at}, "beatsPerMinute": value}
        )

    await store(sessions, "heart-rate", sample(0, 60), sample(1, 70))
    intact = await call(sessions, "intraday", data_type="heart-rate")
    [row] = intact["summaries"]
    assert sorted(item["value"] for item in row["evidence"]) == [60, 70], row
    assert row["supported_seconds"] == 60 and row["time_weighted_mean"] == 65, row
    original = daily_admission.AdmissionBuilder.seal
    changed = []

    def sealed(self):
        book = original(self)
        intraday = [k for k in book.reductions if k[1] == "intraday"]
        assert intraday
        changed.append(True)
        if case == "pulse":
            kept = {k: v for k, v in book.reductions.items() if k not in intraday}
            return replace(book, reductions=kept)
        key = intraday[0]
        reduction = book.reductions[key]
        first, *rest = reduction.members
        moved = replace(first, operand=first.operand + 1, source_operand=first.operand + 1)
        return replace(
            book, reductions={**book.reductions, key: replace(reduction, members=(moved, *rest))}
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_admission.AdmissionBuilder, "seal", sealed)
        answer = await call(sessions, "intraday", data_type="heart-rate")
    assert changed
    drift(answer, case)
    assert await call(sessions, "intraday", data_type="heart-rate") == intact


async def check_card_order_is_a_claim(sessions, case):
    """The card's stream order is part of its claim: the producer's Google streams by
    sorted key, then the direct streams. A stored card with its streams reordered (and
    nothing else changed) refuses the read; the intact card answers."""
    await store(sessions, REST, rest())
    await store(sessions, "steps", steps("hour", 20, T0, T0 + HOUR))
    intact = await call(sessions, "baseline")
    assert values(intact), intact
    if case == "intact":
        return

    def reverse(result):
        assert len(result["streams"]) >= 2
        result["streams"].reverse()

    await _forge_cached_result(sessions, reverse)
    drift(await call(sessions, "baseline"), case)
