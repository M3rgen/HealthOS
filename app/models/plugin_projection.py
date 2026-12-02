"""Host ownership and additional normalized fields for plugin-projected health rows."""

from uuid import UUID

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PluginProjectionOutput(Base):
    __tablename__ = "plugin_projection_outputs"

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    normalized_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    row_id: Mapped[UUID]
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    provider: Mapped[str] = mapped_column(String(40))
    source_code: Mapped[str] = mapped_column(String(128))
    output_key: Mapped[str] = mapped_column(String(512))
    channel: Mapped[str] = mapped_column(String(64))
    raw_kind: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str] = mapped_column(String(512))
    record_id: Mapped[str] = mapped_column(String(512))
    source_record_id: Mapped[str] = mapped_column(String(512))
    extra_fields: Mapped[dict] = mapped_column(JSON)
