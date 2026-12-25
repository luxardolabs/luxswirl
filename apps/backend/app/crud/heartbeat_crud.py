"""
Heartbeat CRUD - database queries for heartbeat checks.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.check_model import Check
from app.models.heartbeat_model import Heartbeat

# The most missed heartbeats one pass takes; the next takes the rest.
MAX_OVERDUE = 500


class HeartbeatCRUD:
    """Database queries for heartbeats."""

    @staticmethod
    async def get(db: AsyncSession, check_id: UUID) -> Heartbeat | None:
        return await db.get(Heartbeat, check_id)

    @staticmethod
    async def get_many(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> dict[UUID, Heartbeat]:
        """Those of `check_ids` that are heartbeats, by check, as stored now."""
        if not check_ids:
            return {}
        rows = await db.execute(
            select(Heartbeat)
            .where(Heartbeat.check_id.in_(check_ids))
            .execution_options(populate_existing=True)
        )
        return {row.check_id: row for row in rows.scalars()}

    @staticmethod
    async def save(db: AsyncSession, heartbeat: Heartbeat) -> None:
        db.add(heartbeat)
        await db.flush()

    @staticmethod
    async def check_id_of(db: AsyncSession, token_hash: str) -> UUID | None:
        """The check a token's digest is the address of."""
        return await db.scalar(
            select(Heartbeat.check_id).where(Heartbeat.token_hash == token_hash)
        )

    @staticmethod
    async def lock(db: AsyncSession, check_id: UUID) -> Heartbeat | None:
        """The heartbeat as stored now, held until the transaction ends. Its
        check is held first (`CheckCRUD.key_share_existing`), the order a delete
        of the check takes."""
        return await db.scalar(
            select(Heartbeat)
            .where(Heartbeat.check_id == check_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def move_deadline(
        db: AsyncSession,
        check_id: UUID,
        due_at: datetime,
        called_at: datetime | None = None,
    ) -> None:
        """Set when the next call is missed, and when the job last called."""
        values = {"due_at": due_at}
        if called_at is not None:
            values["last_call_at"] = called_at
        await db.execute(
            update(Heartbeat).where(Heartbeat.check_id == check_id).values(**values)
        )

    @staticmethod
    async def overdue(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[UUID]:
        """The heartbeats whose deadline has passed, the longest first. None is
        missed before its whole grace has passed since `started_at`: while the
        server was down no call could reach it."""
        excused = started_at + func.make_interval(
            0, 0, 0, 0, 0, 0, Heartbeat.grace_seconds
        )
        result = await db.execute(
            select(Heartbeat.check_id)
            .where(Heartbeat.due_at < now, excused < now)
            .order_by(Heartbeat.due_at)
            .limit(MAX_OVERDUE)
        )
        return list(result.scalars())

    @staticmethod
    async def excuse_disabled(db: AsyncSession, now: datetime) -> None:
        """Move the passed deadlines of disabled checks on by a whole period, so
        one enabled again is waited for afresh."""
        await db.execute(
            update(Heartbeat)
            .where(
                Heartbeat.due_at < now,
                Heartbeat.check_id == Check.id,
                Check.enabled.is_(False),
            )
            .values(
                due_at=now
                + func.make_interval(
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    func.coalesce(
                        Check.interval_seconds, int(timedelta(days=1).total_seconds())
                    )
                    + Heartbeat.grace_seconds,
                )
            )
            .execution_options(synchronize_session=False)
        )
