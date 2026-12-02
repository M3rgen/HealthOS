"""Transactional, generation-fenced transfer of one existing login across one planned boot."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Table, delete, insert, select, update

from app.db.contracts import TransactionSessions


class RestartSessionRepository:
    """Uses the three mapped tables supplied by the serving application's composition."""

    def __init__(
        self, sessions: TransactionSessions, *, slots: Table, operations: Table, handoffs: Table
    ) -> None:
        self.sessions = sessions
        self.slots = slots
        self.operations = operations
        self.handoffs = handoffs

    async def arm(
        self,
        operation: UUID,
        generation: int,
        digest: str,
        now: datetime,
        deadline: datetime,
        expiry: datetime,
    ) -> bool:
        row, slot, op = self.handoffs.c, self.slots.c, self.operations.c
        target = generation + 1
        async with self.sessions.begin() as db:
            # The lifecycle owns one global slot. Take the same slot-before-operation lock.
            active = (
                await db.execute(
                    select(slot.candidate)
                    .where(
                        slot.id == 1,
                        slot.operation_id == str(operation),
                        slot.boot_generation == generation,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if active is None or active.get("restart_boot_generation") != generation:
                return False
            pending = await db.scalar(
                select(op.id)
                .where(
                    op.id == str(operation),
                    op.actor == hashlib.sha256(digest.encode()).hexdigest(),
                    op.stage == "pending_restart",
                    op.status == "running",
                )
                .with_for_update()
            )
            if pending is None:
                return False
            await db.execute(delete(self.handoffs).where(row.boot_generation < target))
            if await db.scalar(
                select(row.session_hash).where(row.boot_generation == target).limit(1)
            ):
                return False
            await db.execute(
                insert(self.handoffs).values(
                    session_hash=digest,
                    operation_id=str(operation),
                    boot_generation=target,
                    armed_at=now,
                    deadline=deadline,
                    original_expiry=expiry,
                )
            )
            return True

    async def revoke(self, digests: set[str]) -> None:
        row = self.handoffs.c
        async with self.sessions.begin() as db:
            await db.execute(
                update(self.handoffs)
                .where(
                    row.session_hash.in_(digests),
                    row.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC))
            )

    async def consume(
        self,
        operation: UUID | None,
        generation: int,
        now: datetime | None,
    ) -> tuple[str, datetime] | None:
        row, op = self.handoffs.c, self.operations.c
        async with self.sessions.begin() as db:
            # An ordinary process or an abandoned planned start invalidates older transfers.
            # A stale process cannot delete a higher generation's handoff.
            result = None
            if now is not None and operation is not None:
                digest = await db.scalar(
                    select(row.session_hash)
                    .where(
                        row.operation_id == str(operation),
                        row.boot_generation == generation,
                        row.consumed_at.is_(None),
                        row.revoked_at.is_(None),
                        row.armed_at <= now,
                        row.deadline > now,
                        row.original_expiry > now,
                    )
                    .with_for_update()
                )
                if digest is not None:
                    ready = await db.scalar(
                        select(op.id).where(
                            op.id == str(operation),
                            op.actor == hashlib.sha256(digest.encode()).hexdigest(),
                            op.status == "succeeded",
                        )
                    )
                    if ready is not None:
                        result = (
                            await db.execute(
                                update(self.handoffs)
                                .where(
                                    row.session_hash == digest,
                                    row.consumed_at.is_(None),
                                    row.revoked_at.is_(None),
                                )
                                .values(consumed_at=now)
                                .returning(row.session_hash, row.original_expiry)
                            )
                        ).one_or_none()
            await db.execute(delete(self.handoffs).where(row.boot_generation <= generation))
            if result is None:
                return None
            expiry = result.original_expiry
            return result.session_hash, expiry.replace(
                tzinfo=UTC
            ) if expiry.tzinfo is None else expiry
