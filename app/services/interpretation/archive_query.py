"""Validated archive query shared by the tool and its interpretation readers."""

from datetime import date, datetime
from re import fullmatch
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.provider_scope import Provider

from .health_windows import bounds, input_bounds, interpretation_window
from .interpretation_types import ACTIONS, BASIS_ACTIONS, Basis

ARCHIVE_PROTOCOL = "bounded/1"
_SECTION_FIELDS = {"section", "file_id", "workout_id"}
_ARCHIVE_FIELDS = {"archive_protocol", "provider", "date_basis", "type_match", *_SECTION_FIELDS}
# A section read names one FIT file or one FIT workout; dates, types and offsets do not apply.
_SECTION_ALLOWED = {
    "action",
    "archive_protocol",
    "provider",
    "timezone",
    "cursor",
    *_SECTION_FIELDS,
}
_SELECTORS = {
    "file_id": r"fit\.([0-9a-f-]{36})\.[0-9a-f]{64}",
    "workout_id": r"raw\.google\.([0-9a-f-]{36})\.[0-9a-f]{64}",
}
_ARCHIVE_COMMON = {
    "action",
    "archive_protocol",
    "provider",
    "data_type",
    "type_match",
    "timezone",
    "limit",
    "offset",
    "cursor",
}


def _canonical_selector(name: str, value: object) -> bool:
    """ASCII, lowercase and a canonical UUID: never a path, URL or another identifier form."""
    if not isinstance(value, str) or not value.isascii():
        return False
    match = fullmatch(_SELECTORS[name], value)
    if match is None:
        return False
    try:
        return str(UUID(match[1])) == match[1]
    except ValueError:
        return False


def _validate_section_shape(fields: dict) -> None:
    selectors = fields.keys() & _SELECTORS.keys()
    if (
        fields.get("action") != "records"
        or fields.keys() - _SECTION_ALLOWED
        or len(selectors) != 1
        or "section" not in fields
        or any(value is None for value in fields.values())
        or fields.get("provider", "fit") != "fit"
    ):
        raise ValueError("Invalid archive section selectors")
    (name,) = selectors
    if not _canonical_selector(name, fields[name]):
        raise ValueError("Invalid archive section selector")
    if "cursor" in fields:
        cursor = fields["cursor"]
        if not isinstance(cursor, str) or not cursor or not cursor.isascii():
            raise ValueError("Invalid archive cursor field")
    if "timezone" in fields and (not isinstance(fields["timezone"], str) or not fields["timezone"]):
        raise ValueError("Invalid archive zone")


def _validate_archive_shape(fields: dict) -> None:
    if fields.keys() & _SECTION_FIELDS:
        _validate_section_shape(fields)
        return
    action = fields.get("action")
    allowed = _ARCHIVE_COMMON | (
        {"start_date", "end_date", "date_basis"} if action == "records" else set()
    )
    if action not in ("inventory", "records") or fields.keys() - allowed:
        raise ValueError("Invalid archive selectors")
    if any(value is None for value in fields.values()):
        raise ValueError("Omit unrestricted archive filters")
    if any(name in fields and type(fields[name]) is not int for name in ("limit", "offset")):
        raise ValueError("Invalid archive page size or offset")
    if "cursor" in fields:
        cursor = fields["cursor"]
        if "offset" in fields or not isinstance(cursor, str) or not cursor or not cursor.isascii():
            raise ValueError("Invalid archive cursor field")
    for name in ("data_type", "timezone"):
        if name in fields and (not isinstance(fields[name], str) or not fields[name]):
            raise ValueError("Invalid archive type or zone")
    if "data_type" in fields:
        fields["data_type"].encode("utf-8")
    if "type_match" in fields and (
        "data_type" not in fields or fields.get("provider") in ("google", "fit")
    ):
        raise ValueError("Native matching needs a type on the widened archive")
    dates = fields.keys() & {"start_date", "end_date"}
    if action == "records" and fields.get("date_basis") != "undated":
        if len(dates) != 2:
            raise ValueError("Archive source dates are required")
        for name in dates:
            value = fields[name]
            if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                raise ValueError("Invalid archive civil date")
    elif dates:
        raise ValueError("Archive dates are unavailable for this mode")


class ArchiveQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "inventory",
        "daily",
        "records",
        "coverage",
        "baseline",
        "analyze",
        "sleep",
        "intraday",
        "sessions",
        "physiology",
        "longitudinal",
        "relationship",
        "devices",
        "context_journal",
    ]
    start_date: date | None = None
    end_date: date | None = None
    data_type: str | None = Field(default=None, max_length=128)
    timezone: str = "UTC"
    offset: int = Field(default=0, ge=0, le=1_000_000)
    limit: int = Field(default=100, ge=1, le=200)

    cursor: str | None = Field(default=None, max_length=2048)
    lookback_days: int = Field(default=56, ge=14, le=90)
    basis: Basis | None = Field(default=None, exclude_if=lambda value: value is None)
    metric: str | None = Field(default=None, max_length=128)
    other_metric: str | None = Field(default=None, max_length=128)
    source: str | None = Field(default=None, max_length=128)
    other_source: str | None = Field(default=None, max_length=128)
    definition: str | None = Field(default=None, max_length=512)
    other_definition: str | None = Field(default=None, max_length=512)
    lags: list[int] = Field(default_factory=lambda: [0], min_length=1, max_length=5)

    archive_protocol: Literal["bounded/1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    provider: Provider | None = Field(default=None, exclude_if=lambda value: value is None)
    date_basis: Literal["source", "undated"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    type_match: Literal["native"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # One FIT file or FIT workout and one of its track sections (bounded/1 records only).
    file_id: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    workout_id: str | None = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None
    )
    section: Literal["track_summary", "samples", "laps", "events"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="before")
    @classmethod
    def validate_archive_shape(cls, fields: object) -> object:
        if isinstance(fields, dict) and fields.keys() & _ARCHIVE_FIELDS:
            if fields.get("archive_protocol") != ARCHIVE_PROTOCOL:
                raise ValueError("Archive-only fields require the bounded protocol")
            _validate_archive_shape(fields)
        return fields

    @model_validator(mode="after")
    def validate_range(self):
        zone = ZoneInfo(self.timezone)
        if self.archive_protocol:
            self.validate_archive_range(zone)
            return self
        if self.action not in ("inventory", "devices"):
            if not self.start_date or not self.end_date:
                raise ValueError("start_date ve end_date gerekli.")
            days = (self.end_date - self.start_date).days + 1
            maximum = (
                366
                if self.action in {"daily", "coverage"}
                else 180
                if self.action == "relationship"
                else 90
                if self.action in ACTIONS
                else 31
            )
            if not 1 <= days <= maximum:
                raise ValueError(f"Bir sorgu en fazla {maximum} gün olabilir.")
            if self.end_date > datetime.now(zone).date():
                raise ValueError("Gelecek tarih seçilemez.")
            try:
                if self.action in ACTIONS:
                    first, last = interpretation_window(
                        self.action, self.start_date, self.end_date, self.lookback_days
                    )
                    input_bounds(first, last, self.timezone)
                else:
                    bounds(self.start_date, self.timezone)
                    bounds(self.end_date, self.timezone)
            except OverflowError as exc:
                raise ValueError(
                    "Sorgunun okuma penceresi temsil edilebilir tarihleri aşıyor."
                ) from exc
        if self.action == "records" and not self.data_type:
            raise ValueError("records sorgusunda data_type gerekli.")
        if self.selected_sleep:
            if (
                self.metric not in (None, "sleep_seconds")
                or self.other_metric is not None
                or self.other_source is not None
                or self.other_definition is not None
                or self.lags != [0]
            ):
                raise ValueError("Seçili uyku için yalnızca sleep_seconds geçerli.")
        elif self.basis is not None and self.action not in BASIS_ACTIONS:
            raise ValueError("basis yalnızca baseline, analyze ve relationship için geçerli.")
        if self.action in ACTIONS:
            metrics = {"steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"}
            if self.offset or (self.metric and self.metric not in metrics):
                raise ValueError("Yorum sorgusunda sürüm 2 imleci ve desteklenen metric kullan.")
            if self.action == "relationship" and (
                not self.metric or self.other_metric not in metrics
            ):
                raise ValueError("relationship iki günlük metric gerektirir.")
            if len(set(self.lags)) != len(self.lags) or any(abs(lag) > 14 for lag in self.lags):
                raise ValueError("Gecikmeler önceden belirlenmiş, tekil ve -14–14 gün olmalı.")
        return self

    def validate_archive_range(self, zone: ZoneInfo) -> None:
        if self.action == "inventory" or self.date_basis == "undated" or self.section is not None:
            return
        first, last = self.date_range()
        if not 1 <= (last - first).days + 1 <= 31 or last > datetime.now(zone).date():
            raise ValueError("Invalid archive source window")
        try:
            self.archive_source_bounds()
        except OverflowError:
            raise ValueError("Unrepresentable archive source window") from None

    def archive_source_bounds(self) -> tuple[datetime, datetime]:
        first, last = self.date_range()
        return bounds(first, self.timezone)[0], bounds(last, self.timezone)[1]

    @property
    def selected_sleep(self) -> bool:
        return self.action == "sleep" and self.basis == "selected"

    def date_range(self) -> tuple[date, date]:
        """The validated (start_date, end_date) of a daily or records query."""
        if self.start_date is None or self.end_date is None:
            raise ValueError("start_date ve end_date gerekli.")
        return self.start_date, self.end_date
