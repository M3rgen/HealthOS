import asyncio
import csv
import io
import json
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import groupby
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import dashboard_explanation
from app.api.deps import ManualWriteRoute, require_job_request
from app.api.read_limits import request_session
from app.core.config import Settings
from app.core.fit import MAX_FIT_RECORDS
from app.core.plugin_health_contract import HealthReadError
from app.core.timeutil import iana_zone
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.db.session import SessionLocal, get_session
from app.schemas.dashboard import (
    BodyMeasurements,
    Dashboard,
    DashboardBaseline,
    History,
    Measurement,
    MeasurementFlag,
    SleepChoiceResult,
    SleepView,
    Workout,
    WorkoutTrackView,
)
from app.schemas.dashboard_explanation import DashboardExplanation
from app.services.archive.manual_flags import REASON_LENGTH, TEST_FLAG
from app.services.dashboard_views import (
    dashboard_daily,
    dashboard_data,
    explanation_capture,
    selected_build_context,
    selected_read,
    sleep_sessions,
)
from app.services.dashboard_views.dashboard_body import body_measurements
from app.services.dashboard_views.dashboard_history import (
    HistoryPageNotFound,
    HistoryReading,
    history_data,
)
from app.services.dashboard_views.dashboard_workouts import create_workout, list_workouts

# Compatibility for callers of the original API helper.
from app.services.dashboard_views.dashboard_workouts import place_workouts as place_workouts
from app.services.interpretation import ArchiveQuery
from app.services.interpretation.dashboard_baseline import (
    DisplayedSelection,
    DisplayedSources,
    dashboard_baseline,
    prepare_baseline,
)
from app.services.providers.garmin_track_view import (
    MIN_POINTS,
    TrackNotFound,
    plan_track,
    track_document,
    workout_track,
)
from app.services.readers import DAILY_METRICS
from app.services.readers.dashboard_manual import (
    MeasurementNotFound,
    create_measurement,
    list_measurements,
    set_measurement_flag,
)
from app.services.readers.dashboard_queries import DashboardQuery
from app.services.readers.dashboard_window import DateWindowError
from app.services.readers.manual_validation import (
    valid_manual_date,
    valid_manual_number,
    valid_manual_text,
    validate_measurement,
    validate_workout,
)


class DashboardRoute(ManualWriteRoute):
    """Reject invalid inputs without echoing values that may not be JSON-serializable."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def window_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(422, dashboard_explanation.MALFORMED_DETAIL) from exc
            except DateWindowError as exc:
                raise HTTPException(422, str(exc)) from exc

        return window_handler


router = APIRouter(prefix="/api/dashboard", tags=["dashboard"], route_class=DashboardRoute)


def dashboard_settings(request: Request) -> Settings | None:
    """Use the host application's configuration when the router is mounted on one."""
    return getattr(request.app.state, "settings", None)


def baseline_sessions() -> SessionFactory:
    """Default archive factory, injectable for the baseline build and read phases."""
    return SessionLocal


class WorkoutInput(BaseModel):
    exercise_type: str
    start_time: datetime
    end_time: datetime
    calories_kcal: Decimal | None = None
    distance_meters: Decimal | None = None

    @field_validator("exercise_type")
    @classmethod
    def valid_type(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 128:
            raise ValueError("Spor türü 1–128 karakter olmalı.")
        return valid_manual_text(value)

    @field_validator("start_time", "end_time")
    @classmethod
    def valid_date(cls, value: datetime) -> datetime:
        return valid_manual_date(value)

    @field_validator("calories_kcal", "distance_meters")
    @classmethod
    def valid_number(cls, value: Decimal | None) -> Decimal | None:
        return valid_manual_number(value)

    @model_validator(mode="after")
    def valid_workout(self):
        validate_workout(self.model_dump(), now=datetime.now(UTC))
        return self


@router.post(
    "/workouts",
    status_code=201,
    dependencies=[Depends(require_job_request)],
    response_model=Workout,
)
async def add_workout(body: WorkoutInput, session: AsyncSession = Depends(get_session)) -> Workout:
    result = await create_workout(session, body.model_dump())
    await session.commit()
    return result


@router.get("/workouts", response_model=list[Workout])
async def workouts(
    month: date | None = None,
    timezone: str = "UTC",
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> list[Workout]:
    zone = check_zone(timezone)
    current = datetime.now(zone).date()
    first = (month or current).replace(day=1)
    if first > current:
        raise HTTPException(422, "Gelecek ay seçilemez.")
    return await list_workouts(session, first, zone, settings=settings)


@router.get("/workouts/{workout_id}/track", response_model=WorkoutTrackView)
async def workout_track_view(
    workout_id: uuid.UUID,
    max_points: int | None = Query(None, ge=MIN_POINTS, le=MAX_FIT_RECORDS),
    session: AsyncSession = Depends(get_session),
) -> Response | WorkoutTrackView:
    """A listed FIT workout's track (docs/reference/api.md); ``{"track": null}`` without one.

    The read ends before the body is produced; the body streams in bounded chunks.
    """
    try:
        track = await workout_track(session, workout_id)
    except TrackNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    await session.rollback()  # Read-only: release the connection before streaming.
    if track is None:
        return {"track": None}
    plan = await asyncio.to_thread(plan_track, track.stored, max_points)
    return StreamingResponse(
        track_document(track, plan),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def check_zone(timezone: str) -> ZoneInfo:
    try:
        return iana_zone(timezone)
    except ValueError as exc:
        raise HTTPException(422, "Geçerli bir saat dilimi seçin.") from exc


@dataclass(frozen=True)
class DashboardParameters:
    days: int = Query(7, ge=1, le=31)
    end_date: date | None = None
    timezone: str = "UTC"


@router.get("", response_model=Dashboard, name="dashboard")
async def dashboard_http(
    request: Request,
    response: Response,
    params: Annotated[DashboardParameters, Depends()],
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> Dashboard:
    days, end_date, timezone = params.days, params.end_date, params.timezone
    if not dashboard_explanation.opted_in(request.headers):
        return await dashboard(days, end_date, timezone, session, settings)
    owner = dashboard_explanation.owner(request, settings)
    if owner is None:
        response.headers[dashboard_explanation.BOARD_HEADER] = dashboard_explanation.publish(
            None, None
        )
        return await dashboard(days, end_date, timezone, session, settings)
    query, _ = _dashboard_query(days, end_date, timezone)
    capture = explanation_capture.BoardCapture()
    async with database(session).readonly(session, repeatable=True):
        result = await dashboard_data(
            session,
            query=query,
            settings=settings,
            include_selected_sources=True,
            capture=capture,
            profile_origin=True,
        )
    response.headers[dashboard_explanation.BOARD_HEADER] = dashboard_explanation.publish(
        owner, capture.board
    )
    return result


router.add_api_route(
    "/explanation",
    dashboard_explanation.explanation,
    methods=["GET"],
    response_model=DashboardExplanation,
    responses=dashboard_explanation.EXPLANATION_RESPONSES,
)


async def dashboard(
    days: int = Query(7, ge=1, le=31),
    end_date: date | None = None,
    timezone: str = "UTC",
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> Dashboard:
    query, _ = _dashboard_query(days, end_date, timezone)
    return await dashboard_data(
        session,
        query=query,
        settings=settings,
        include_selected_sources=True,
        profile_origin=True,
    )


def _dashboard_query(
    days: int, end_date: date | None, timezone: str
) -> tuple[DashboardQuery, date]:
    zone = check_zone(timezone)
    today = datetime.now(zone).date()
    end_date = end_date or today
    if end_date > today:
        raise HTTPException(422, "Gelecek tarih seçilemez.")
    return DashboardQuery(end_date, days, timezone), today


@dataclass(frozen=True)
class BodyParameters:
    days: int = Query(60, ge=1, le=366)
    end_date: date | None = None
    timezone: str = "UTC"


@router.get("/body", response_model=BodyMeasurements)
async def body(
    params: Annotated[BodyParameters, Depends()],
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> BodyMeasurements:
    """Every counted height, weight, body fat and muscle record of the civil days, per metric
    oldest first, and the newest one before them (docs/reference/api.md). Records only."""
    query, _ = _dashboard_query(params.days, params.end_date, params.timezone)
    async with database(session).readonly(session, repeatable=True):
        return await body_measurements(session, query, settings=settings)


@dataclass(frozen=True)
class BaselineRequest:
    request: Request
    response: Response


def baseline_request(request: Request, response: Response) -> BaselineRequest:
    return BaselineRequest(request, response)


@router.get("/baseline", response_model=DashboardBaseline)
async def baseline(
    http: Annotated[BaselineRequest, Depends(baseline_request)],
    sessions: Annotated[SessionFactory, Depends(baseline_sessions)],
    end_date: date | None = None,
    timezone: str = "UTC",
    selection_key: Annotated[str | None, Query(pattern=r"^[0-9a-f]{16}$")] = None,
    displayed_sources: Annotated[str | None, Query(max_length=1536)] = None,
) -> DashboardBaseline:
    zone = check_zone(timezone)
    end_date = end_date or datetime.now(zone).date()
    try:
        ArchiveQuery(action="baseline", start_date=end_date, end_date=end_date, timezone=timezone)
        if (selection_key is None) != (displayed_sources is None):
            raise ValueError("Both selection parameters are required together")
        displayed = (
            DisplayedSelection(
                selection_key, DisplayedSources.model_validate_json(displayed_sources).root
            )
            if selection_key is not None and displayed_sources is not None
            else None
        )
    except ValueError as exc:
        raise HTTPException(422, "Girdi geçersiz. Lütfen değerleri kontrol edin.") from exc
    context = selected_build_context(dashboard_settings(http.request))
    await prepare_baseline(sessions, end_date, timezone, context=context)
    indices: dict[str, int] = {}
    async with request_session(sessions, http.request) as session:
        answer = await dashboard_baseline(
            session, end_date, timezone, context=context, displayed=displayed, row_indices=indices
        )
    if displayed is not None:
        http.response.headers["X-HealthOS-Baseline-Rows"] = json.dumps(
            indices, separators=(",", ":")
        )
    return answer


@router.get("/history", response_model=History)
async def metric_history(
    metric: Literal["steps", "sleep", "heart"],
    page: int = Query(1, ge=1),
    timezone: str = "UTC",
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> History:
    """Thirty civil days per page, newest first, through the full valid archive."""
    zone = check_zone(timezone)
    today = datetime.now(zone).date()
    try:
        return await history_data(
            session, metric, page, timezone, today, reading=HistoryReading(settings=settings)
        )
    except HistoryPageNotFound as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/sleep", response_model=SleepView)
async def dashboard_sleep(
    days: int = Query(7, ge=1, le=31),
    end_date: date | None = None,
    timezone: str = "UTC",
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> SleepView:
    zone = check_zone(timezone)
    end_date = end_date or datetime.now(zone).date()
    if end_date > datetime.now(zone).date():
        raise HTTPException(422, "Gelecek tarih seçilemez.")
    return await sleep_sessions.sleep_view(
        session, query=DashboardQuery(end_date, days, timezone), settings=settings
    )


class SleepChoiceInput(BaseModel):
    date: date
    timezone: str
    key: str = Field(pattern=r"^sleep\.[0-9a-f]{32}$")
    choice: Literal["main", "auto"]


@router.post(
    "/sleep/main",
    dependencies=[Depends(require_job_request)],
    response_model=SleepChoiceResult,
)
async def set_sleep_main(
    body: SleepChoiceInput,
    response: Response,
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
) -> SleepChoiceResult:
    zone = check_zone(body.timezone)
    if body.date > datetime.now(zone).date():
        raise HTTPException(422, "Gelecek tarih seçilemez.")
    try:
        result = await sleep_sessions.choose_main_sleep(
            session,
            query=sleep_sessions.SleepChoiceQuery(body.date, body.timezone, body.key, body.choice),
            settings=settings,
        )
    except sleep_sessions.SleepSessionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except sleep_sessions.SleepSessionNotChoosable as exc:
        if exc.reason == "source_too_long":
            raise HTTPException(422, "Bu oturumun kaynak adı kaydedilemeyecek kadar uzun.") from exc
        raise HTTPException(409, "Bu uyku oturumu ana uyku olarak seçilemez.") from exc
    await session.commit()
    response.status_code = 201 if result["changed"] else 200
    return result


@dataclass(frozen=True)
class ExportColumns:
    evidence: bool = False
    provenance: bool = False

    @property
    def include_origins(self) -> bool:
        return self.provenance or self.evidence


DEFAULT_EXPORT_COLUMNS = ExportColumns()


@router.get("/export.csv")
async def export(
    days: int = Query(7, ge=1, le=31),
    end_date: date | None = None,
    timezone: str = "UTC",
    session: AsyncSession = Depends(get_session),
    settings: Annotated[Settings | None, Depends(dashboard_settings)] = None,
    *,
    columns: Annotated[ExportColumns, Depends()] = DEFAULT_EXPORT_COLUMNS,
) -> Response:
    query, today = _dashboard_query(days, end_date, timezone)
    try:
        selected = await selected_read.dashboard_cells(
            session, query, settings=settings, trace=columns.evidence
        )
    except HealthReadError as exc:
        raise HTTPException(503, detail=exc.code) from exc
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    header = ["date", *DAILY_METRICS, "status", "timezone"]
    if columns.include_origins:
        header.extend(("source", "provider"))
    if columns.evidence:
        header.append("evidence_digest")
    writer.writerow(header)
    groups = [tuple(cells) for _, cells in groupby(selected.days, key=lambda cell: cell.date)]
    for cells in reversed(groups):
        writer.writerow(_export_row(cells, timezone, today, columns))
    return Response(
        "\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="healthos-{query.end_date}.csv"',
            "Cache-Control": "no-store",
        },
    )


def _export_row(
    cells: tuple[selected_read.SelectedDay, ...], timezone: str, today: date, columns: ExportColumns
) -> list[object]:
    day = cells[0].date
    winners = {cell.metric: cell.raw_selection for cell in cells}
    values = [item.value if item else None for item in winners.values()]
    status = dashboard_daily.day_status(sum(item is not None for item in values), day == today)
    row: list[object] = [day, *values, status, timezone]
    if not columns.include_origins:
        return row
    sources = {metric: item.source if item else None for metric, item in winners.items()}
    providers = {metric: item.provider if item else None for metric, item in winners.items()}
    parts: list[object] = [sources, providers]
    if columns.evidence:
        parts.append({cell.metric: _export_digest(cell) for cell in cells})
    row.extend(json.dumps(part, separators=(",", ":")) for part in parts)
    return row


def _export_digest(cell: selected_read.SelectedDay) -> str | dict[str, str | None] | None:
    if cell.evidence_unavailable_reason is not None:
        return {"digest": None, "reason": cell.evidence_unavailable_reason}
    return cell.evidence.digest if cell.evidence is not None else None


class MeasurementInput(BaseModel):
    metric: Literal["height", "weight", "body_fat", "muscle"]
    value: Decimal
    measured_at: datetime

    @field_validator("measured_at")
    @classmethod
    def valid_date(cls, value: datetime) -> datetime:
        value = valid_manual_date(value)
        return value

    @model_validator(mode="after")
    def valid_value(self):
        validate_measurement(self.model_dump(), now=datetime.now(UTC))
        return self


@router.post(
    "/measurements",
    status_code=201,
    dependencies=[Depends(require_job_request)],
    response_model=Measurement,
)
async def add_measurement(
    body: MeasurementInput, session: AsyncSession = Depends(get_session)
) -> Measurement:
    result = await create_measurement(session, body.model_dump())
    await session.commit()
    return result


@router.get("/measurements", response_model=list[Measurement])
async def measurements(session: AsyncSession = Depends(get_session)) -> list[Measurement]:
    return await list_measurements(session)


class FlagInput(BaseModel):
    flag: Literal["test"] = TEST_FLAG
    reason: str | None = None

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        if value and len(value) > REASON_LENGTH:
            raise ValueError(f"Açıklama en fazla {REASON_LENGTH} karakter olmalı.")
        return valid_manual_text(value) if value else None


async def _flag(
    session: AsyncSession,
    measurement_id: uuid.UUID,
    body: FlagInput | None,
    flagged: bool,
    response: Response,
) -> MeasurementFlag:
    body = body or FlagInput()
    try:
        result = await set_measurement_flag(
            session, measurement_id, body.flag, flagged, body.reason
        )
    except MeasurementNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    await session.commit()
    # Already in that state: nothing was added.
    response.status_code = 201 if result["changed"] else 200
    return result


@router.post(
    "/measurements/{measurement_id}/flag",
    dependencies=[Depends(require_job_request)],
    response_model=MeasurementFlag,
)
async def flag_measurement(
    measurement_id: uuid.UUID,
    response: Response,
    body: FlagInput | None = None,
    session: AsyncSession = Depends(get_session),
) -> MeasurementFlag:
    """Flag a measurement (``test``: a test entry). Appends an event; the entry is unchanged."""
    return await _flag(session, measurement_id, body, True, response)


@router.post(
    "/measurements/{measurement_id}/unflag",
    dependencies=[Depends(require_job_request)],
    response_model=MeasurementFlag,
)
async def unflag_measurement(
    measurement_id: uuid.UUID,
    response: Response,
    body: FlagInput | None = None,
    session: AsyncSession = Depends(get_session),
) -> MeasurementFlag:
    """Clear a flag. Appends an event too: the earlier decision stays as history."""
    return await _flag(session, measurement_id, body, False, response)
