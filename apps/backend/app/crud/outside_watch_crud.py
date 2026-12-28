"""
Outside watch CRUD - the one address told that the server is alive.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outside_watch_model import OUTSIDE_WATCH_ID, OutsideWatch


class OutsideWatchCRUD:
    """Database queries for the outside watch."""

    @staticmethod
    async def get(db: AsyncSession, *, lock: bool = False) -> OutsideWatch | None:
        """The watch, its row held to the end of the transaction with `lock`."""
        query = select(OutsideWatch).where(OutsideWatch.id == OUTSIDE_WATCH_ID)
        if lock:
            query = query.with_for_update()
        found: OutsideWatch | None = await db.scalar(query)
        return found

    @staticmethod
    async def make(db: AsyncSession, url: str, interval_minutes: int) -> OutsideWatch:
        """Make the one row, held to the end of the transaction; the one another
        transaction made meanwhile, once that ends, when there is one."""
        await db.execute(
            insert(OutsideWatch)
            .values(id=OUTSIDE_WATCH_ID, url=url, interval_minutes=interval_minutes)
            .on_conflict_do_nothing()
        )
        found = await db.scalars(
            select(OutsideWatch)
            .where(OutsideWatch.id == OUTSIDE_WATCH_ID)
            .with_for_update()
        )
        return found.one()

    @staticmethod
    async def save(db: AsyncSession, watch: OutsideWatch) -> OutsideWatch:
        await db.flush()
        await db.refresh(watch)
        return watch

    @staticmethod
    async def delete(db: AsyncSession) -> bool:
        """Forget it; whether there was one."""
        gone = await db.scalars(
            delete(OutsideWatch)
            .where(OutsideWatch.id == OUTSIDE_WATCH_ID)
            .returning(OutsideWatch.id)
        )
        return gone.first() is not None

    @staticmethod
    async def take_turn(db: AsyncSession, now: datetime) -> bool:
        """Take the call that is due at `now`: of several server processes, one makes
        it. False when none is due, or another took it."""
        due_every = OutsideWatch.interval_minutes * timedelta(minutes=1)
        taken = await db.scalars(
            update(OutsideWatch)
            .where(
                OutsideWatch.id == OUTSIDE_WATCH_ID,
                OutsideWatch.is_enabled.is_(True),
                or_(
                    OutsideWatch.last_called_at.is_(None),
                    OutsideWatch.last_called_at + due_every <= now,
                ),
            )
            .values(last_called_at=now, held_back=None, updated_at=func.now())
            .returning(OutsideWatch.id)
            .execution_options(synchronize_session=False)
        )
        return taken.first() is not None

    @staticmethod
    async def note(
        db: AsyncSession,
        *,
        called_at: datetime | None = None,
        **values: datetime | str | None,
    ) -> None:
        """Record how a call went, or why there is none; of the call made at
        `called_at`, only while that is the last."""
        query = update(OutsideWatch).where(OutsideWatch.id == OUTSIDE_WATCH_ID)
        if called_at is not None:
            query = query.where(OutsideWatch.last_called_at == called_at)
        await db.execute(
            query.values(**values).execution_options(synchronize_session=False)
        )
