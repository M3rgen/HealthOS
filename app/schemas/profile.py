"""The person's own profile answers; `sex` is None until it is answered."""

from datetime import datetime
from typing import Literal, TypedDict

Sex = Literal["male", "female"]


class Profile(TypedDict):
    sex: Sex | None
    updated_at: datetime | None
