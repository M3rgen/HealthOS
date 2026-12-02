from __future__ import annotations

from sqlalchemy import CheckConstraint, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class UserProfile(TimestampMixin, Base):
    """Single row (id=1) holding the person's own profile answers, shared by every device.

    No row means nothing was ever answered. A row whose `sex` is NULL means the answer was
    cleared on purpose; the deployment seed (HEALTHOS_PROFILE_SEX) writes only while there is
    no row at all, so it never replaces a choice made in the interface.
    """

    __tablename__ = "user_profile"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("sex IN ('male', 'female')", name="sex"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    sex: Mapped[str | None] = mapped_column(String(6), nullable=True)
