"""Apple device rows from source bookkeeping, using the host's relay matcher."""

from collections.abc import Sequence
from hashlib import sha256
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_types import CandidateKey, DeviceCandidate, DeviceMerge
from app.core.providers import APPLE, GOOGLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.models.apple import AppleSource

from .plugin_devices import match_relayed_devices, plugin_device_row


def _form_factor(*labels: str | None) -> Literal["watch", "phone", "tablet", "other"]:
    for label in labels:
        words = (label or "").casefold()
        if "watch" in words:
            return "watch"
        if "iphone" in words:
            return "phone"
        if "ipad" in words:
            return "tablet"
    return "other"


def _device_row(source: AppleSource) -> dict:
    digest = sha256(source.source_name.encode()).hexdigest()[:10]
    factor = _form_factor(source.device, source.source_name)
    row = plugin_device_row(
        DeviceCandidate(
            CandidateKey(HEALTH_KIT, APPLE, f"apple-{digest}"),
            source.source_name,
            model=source.device,
            form_factor=factor,
            first_import=as_utc(source.first_seen_at),
            last_import=as_utc(source.last_seen_at),
            last_data=as_utc(source.last_data_at),
            channels=tuple(source.channels),
        )
    )
    row.pop("record_counts")  # The source ledger has a total and a list of types.
    row.update(
        form_factor=factor.upper() if factor != "other" else None,
        manufacturer="Apple" if factor != "other" else None,
        data_types=list(source.data_types),
        data_type_count=len(source.data_types),
        records=source.records,
    )
    return row


async def apple_device_rows(session: AsyncSession) -> list[dict]:
    sources = await session.scalars(select(AppleSource).order_by(AppleSource.source_name))
    return [_device_row(source) for source in sources]


def relayed_apple_devices(devices: Sequence[DeviceCandidate]) -> tuple[DeviceMerge, ...]:
    return match_relayed_devices(devices, HEALTH_KIT, APPLE, GOOGLE)
