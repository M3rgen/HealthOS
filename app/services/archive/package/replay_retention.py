"""Keep stored rows in opt-out exports when exact replay cannot represent them."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.providers import DEMO
from app.db.base import Base
from app.models.plugin_projection import PluginProjectionOutput

from .rebuild_contract import (
    Omissions,
    ReplayAdapters,
    ReplayInputUnavailable,
    Row,
    projection_recipe,
    sample_input,
)


@dataclass(frozen=True, slots=True)
class ReplayRetention:
    session: AsyncSession
    omitted: Omissions
    adapters: ReplayAdapters

    async def keep_normalized(self, name: str, row: Row) -> bool:
        try:
            if row["provider"] == DEMO:
                table = Base.metadata.tables[name]
                stored = (
                    (await self.session.execute(select(table).where(table.c.id == row["id"])))
                    .mappings()
                    .one()
                )
                await sample_input(self.session, name, dict(stored), self.adapters)
            else:
                ledger = PluginProjectionOutput.__table__
                output = (
                    (
                        await self.session.execute(
                            select(ledger).where(
                                ledger.c.kind == name, ledger.c.row_id == row["id"]
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                await self._projection(dict(output))
        except ReplayInputUnavailable:
            return True
        return False

    async def keep_derived(self, name: str, row: Row) -> bool:
        if name == "plugin_projection_outputs":
            try:
                # The record can have wide extra_fields, so read the SDK values here.
                table = PluginProjectionOutput.__table__
                ledger = (
                    (
                        await self.session.execute(
                            select(table).where(
                                table.c.kind == row["kind"],
                                table.c.normalized_key == row["normalized_key"],
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                await self._projection(dict(ledger))
            except ReplayInputUnavailable:
                return True
            return False
        if name == "garmin_tracks":
            return row["method_version"] != 1
        if self.adapters.cache_limitation is not None:
            return await self.adapters.cache_limitation(self.session, name, row) is not None
        return (await self.adapters.cache(self.session, name, row)).limitation is not None

    async def _projection(self, ledger: Row):
        return await projection_recipe(self.session, ledger, self.omitted, self.adapters)
