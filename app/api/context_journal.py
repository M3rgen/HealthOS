"""Private API for the owner's context journal."""

import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ManualWriteRoute, require_job_request
from app.api.read_limits import READ_METHODS
from app.core.logging import error_diagnostics
from app.core.sqlstate import QUERY_CANCELED, extract
from app.core.timeutil import as_utc
from app.db.request_sessions import read_limit
from app.db.session import get_session
from app.schemas.context_journal import (
    ContextJournalEntry,
    ContextJournalLabel,
    ContextJournalLabels,
    ContextJournalPage,
    ContextStatementInput,
    LabelInput,
    WithdrawInput,
)
from app.services.archive import (
    MAX_WINDOW,
    JournalEntryView,
    JournalLabelView,
    JournalRefused,
    Statement,
    add_label,
    journal_entries,
    journal_labels,
    record_statement,
    withdraw,
)

logger = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}
Session = Annotated[AsyncSession, Depends(get_session)]


class JournalRoute(ManualWriteRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def journal_handler(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError:
                status, detail = 422, {"code": "invalid_input"}
            except JournalRefused as exc:
                status, detail = exc.status, {"code": exc.code}
                if exc.code == "invalid_label":
                    detail["field"] = "name"
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **NO_STORE}
                raise
            except Exception as exc:
                if request.method in READ_METHODS:
                    if read_limit.get() and extract(exc) == QUERY_CANCELED:
                        raise  # The request session rolls back and reports the timeout.
                    logger.warning("Context journal read failed", extra=error_diagnostics(exc))
                elif not isinstance(exc, SQLAlchemyError):
                    raise
                status, detail = 500, {"code": "storage_error"}
            else:
                response.headers.update(NO_STORE)
                return response
            raise HTTPException(status, detail, headers=NO_STORE)

        return journal_handler


router = APIRouter(
    prefix="/api/context-journal", tags=["context-journal"], route_class=JournalRoute
)


def _entry(view: JournalEntryView) -> ContextJournalEntry:
    return ContextJournalEntry.model_validate(view)


def _label(view: JournalLabelView) -> ContextJournalLabel:
    return ContextJournalLabel.model_validate(view)


async def _write_status(session: AsyncSession, response: Response, created: bool) -> None:
    await session.commit()
    response.status_code = 201 if created else 200


@router.post(
    "/entries",
    status_code=201,
    response_model=ContextJournalEntry,
    dependencies=[Depends(require_job_request)],
)
async def create_entry(
    body: ContextStatementInput, session: Session, response: Response
) -> ContextJournalEntry:
    view, created = await record_statement(
        session, body.id, Statement(**body.model_dump(exclude={"id"}))
    )
    await _write_status(session, response, created)
    return _entry(view)


@router.post(
    "/entries/{entry_id}/correct",
    status_code=201,
    response_model=ContextJournalEntry,
    dependencies=[Depends(require_job_request)],
)
async def correct_entry(
    entry_id: UUID, body: ContextStatementInput, session: Session, response: Response
) -> ContextJournalEntry:
    view, created = await record_statement(
        session, body.id, Statement(**body.model_dump(exclude={"id"})), supersedes=entry_id
    )
    await _write_status(session, response, created)
    return _entry(view)


@router.post(
    "/entries/{entry_id}/withdraw",
    status_code=201,
    response_model=ContextJournalEntry,
    dependencies=[Depends(require_job_request)],
)
async def withdraw_entry(
    entry_id: UUID, body: WithdrawInput, session: Session, response: Response
) -> ContextJournalEntry:
    view, created = await withdraw(session, body.id, entry_id, body.timezone)
    await _write_status(session, response, created)
    return _entry(view)


@router.get("/entries", response_model=ContextJournalPage)
async def list_entries(
    start: AwareDatetime, end: AwareDatetime, session: Session, history: bool = False
) -> ContextJournalPage:
    try:
        start, end = as_utc(start), as_utc(end)
    except OverflowError:
        raise JournalRefused(422, "range_invalid") from None
    if end <= start or end - start > MAX_WINDOW:
        raise JournalRefused(422, "range_invalid")
    entries, chain = await journal_entries(session, start, end, history)
    return ContextJournalPage(
        start=start,
        end=end,
        entries=[_entry(view) for view in entries],
        history=[_entry(view) for view in chain],
    )


@router.get("/labels", response_model=ContextJournalLabels)
async def list_labels(session: Session) -> ContextJournalLabels:
    return ContextJournalLabels(labels=[_label(view) for view in await journal_labels(session)])


@router.post(
    "/labels",
    status_code=201,
    response_model=ContextJournalLabel,
    dependencies=[Depends(require_job_request)],
)
async def create_label(
    body: LabelInput, session: Session, response: Response
) -> ContextJournalLabel:
    try:
        view, created = await add_label(session, body.kind, body.name)
        await _write_status(session, response, created)
        return _label(view)
    except JournalRefused:
        raise
    except Exception:
        pass
    raise JournalRefused(500, "storage_error")
