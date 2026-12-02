"""Plan progress state accepts only the active plan's shopping identifiers."""

import logging
from copy import deepcopy

import pytest
from support.plans import sample

from app.models.plan import PlanState
from app.schemas.plan import PlanStateBody
from app.services.operations import plans
from app.services.operations.plan_validation import InvalidPlan, shopping_ids, validate_document
from app.services.operations.plans import get_plan, import_document, log_import, put_state


def known_ids(document):
    return list(shopping_ids(validate_document(document).shopping))


async def test_empty_archive_has_no_plan(sessions):
    async with sessions() as session:
        assert await get_plan(session) == {"plan": None}


async def test_progress_requires_an_imported_plan(sessions):
    async with sessions.begin() as session:
        with pytest.raises(InvalidPlan) as failure:
            await put_state(session, PlanStateBody(start_date=None, checked_item_ids=[]))
    assert (failure.value.path, failure.value.rule) == ("$", "no_plan")


async def test_progress_is_saved_and_replaced_for_the_active_plan(sessions):
    document = sample()
    ids = known_ids(document)
    assert len(ids) >= 2
    async with sessions.begin() as session:
        await import_document(session, document)
    body = PlanStateBody(start_date="2026-11-02", checked_item_ids=ids[:1])
    async with sessions.begin() as session:
        assert await put_state(session, body) == {
            "start_date": "2026-11-02",
            "checked_item_ids": ids[:1],
        }
    async with sessions.begin() as session:
        await put_state(session, PlanStateBody(start_date=None, checked_item_ids=ids[:2]))
    async with sessions() as session:
        row = await session.get(PlanState, 1)
        assert row.start_date is None and row.checked_item_ids == ids[:2]
        assert (await get_plan(session))["state"] == {
            "start_date": None,
            "checked_item_ids": ids[:2],
        }


async def test_progress_from_an_older_plan_is_hidden_after_a_new_import(sessions):
    document = sample()
    ids = known_ids(document)
    async with sessions.begin() as session:
        await import_document(session, document)
    async with sessions.begin() as session:
        await put_state(session, PlanStateBody(start_date="2026-11-02", checked_item_ids=ids))
    newer = deepcopy(document)
    newer["meta"]["title"] = "Yeni sentetik plan"
    newer["shopping"]["one_off"] = []
    async with sessions.begin() as session:
        await import_document(session, newer)
    async with sessions() as session:
        state = (await get_plan(session))["state"]
    assert state == {"start_date": "2026-11-02", "checked_item_ids": known_ids(newer)}
    assert set(known_ids(newer)) < set(ids)


@pytest.mark.parametrize(
    ("checked", "rule"),
    [(["unknown-item"], "unknown_identifier"), (None, "duplicate_identifier")],
)
async def test_progress_refuses_unknown_or_repeated_items(sessions, checked, rule):
    document = sample()
    ids = known_ids(document)
    async with sessions.begin() as session:
        await import_document(session, document)
    items = checked if checked is not None else [ids[0], ids[0]]
    async with sessions.begin() as session:
        with pytest.raises(InvalidPlan) as failure:
            await put_state(session, PlanStateBody(start_date=None, checked_item_ids=items))
    assert (failure.value.path, failure.value.rule) == ("$.checked_item_ids", rule)
    async with sessions() as session:
        assert await session.get(PlanState, 1) is None


async def test_import_log_carries_counts_without_content(sessions, caplog):
    document = sample()
    async with sessions.begin() as session:
        version, added = await import_document(session, document)
    with caplog.at_level(logging.INFO, plans.logger.name):
        log_import(version, added)
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "PLAN_IMPORT"]
    assert record.version == version.id and record.added is True
    assert document["meta"]["title"] not in caplog.text
