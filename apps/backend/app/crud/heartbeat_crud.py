"""
Heartbeat CRUD - database queries for heartbeat checks.
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD, within_its_run
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.heartbeat_model import Heartbeat

# The most missed heartbeats one pass takes; the next takes the rest.
MAX_OVERDUE = 500
# How often a job runs whose check has no interval of its own.
DEFAULT_PERIOD_SECONDS = 86_400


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
    async def last_outputs(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> dict[UUID, str]:
        """What the job of each of `check_ids` said as it last failed, while that is
        its last result."""
        if not check_ids:
            return {}
        rows = await db.execute(
            select(CheckResult.check_id, CheckResult.response_data)
            .join(
                Heartbeat,
                and_(
                    Heartbeat.check_id == CheckResult.check_id,
                    Heartbeat.last_result_at == CheckResult.timestamp,
                ),
            )
            .where(
                Heartbeat.check_id.in_(check_ids),
                Heartbeat.last_success.is_(False),
                CheckResult.response_data.is_not(None),
            )
        )
        return {check_id: output for check_id, output in rows if output}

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
    async def of_digest(db: AsyncSession, token_hash: str) -> Heartbeat | None:
        """The heartbeat a token's digest is the address of."""
        return await db.scalar(
            select(Heartbeat).where(Heartbeat.token_hash == token_hash)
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
        """Set when the next call is missed, and when the job last called, from
        when the next is waited for."""
        values = {"due_at": due_at}
        if called_at is not None:
            values["last_call_at"] = values["waiting_since"] = called_at
        await db.execute(
            update(Heartbeat).where(Heartbeat.check_id == check_id).values(**values)
        )

    @staticmethod
    async def overdue(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[UUID]:
        """The enabled heartbeats whose deadline has passed, the longest first, but for
        one in a run that is still within the limit for one run. None is
        missed before its whole grace has passed since `started_at`: while the
        server was down no call could reach it."""
        excused = started_at + func.make_interval(
            0, 0, 0, 0, 0, 0, Heartbeat.grace_seconds
        )
        result = await db.execute(
            select(Heartbeat.check_id)
            .join(Check, Check.id == Heartbeat.check_id)
            .where(
                Heartbeat.due_at < now,
                excused < now,
                Check.enabled.is_(True),
                ~within_its_run(now),
            )
            .order_by(Heartbeat.due_at)
            .limit(MAX_OVERDUE)
        )
        return list(result.scalars())

    @staticmethod
    async def down(db: AsyncSession) -> list[UUID]:
        """The enabled heartbeats that are down, the longest since their last
        result first."""
        result = await db.execute(
            select(Heartbeat.check_id)
            .join(Check, Check.id == Heartbeat.check_id)
            .where(Heartbeat.last_success.is_(False), Check.enabled.is_(True))
            .order_by(Heartbeat.last_result_at)
            .limit(MAX_OVERDUE)
        )
        return list(result.scalars())

    @staticmethod
    async def record_standing(
        db: AsyncSession, check_id: UUID, *, success: bool, at: datetime
    ) -> None:
        """Keep what the check's newest result says."""
        await db.execute(
            update(Heartbeat)
            .where(Heartbeat.check_id == check_id)
            .values(last_success=success, last_result_at=at)
        )

    @staticmethod
    async def disabled_on_a_schedule(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> list[Heartbeat]:
        """Those of `check_ids` that are disabled and run on a schedule, each with
        its check."""
        if not check_ids:
            return []
        rows = await db.execute(
            select(Heartbeat)
            .join(Heartbeat.check)
            .options(contains_eager(Heartbeat.check))
            .where(
                Heartbeat.check_id.in_(check_ids),
                Heartbeat.schedule.is_not(None),
                Check.enabled.is_(False),
            )
        )
        return list(rows.scalars())

    @staticmethod
    async def wait_afresh(
        db: AsyncSession, check_ids: Sequence[UUID], now: datetime
    ) -> None:
        """Wait a whole period and grace from `now` for those of `check_ids` that
        are disabled heartbeats, about to be enabled; how they stood before says
        nothing of now. Their checks are held already, as a delete holds them."""
        if not check_ids:
            return
        await HeartbeatActivityCRUD.lose_of_disabled(db, check_ids)
        await db.execute(
            update(Heartbeat)
            .where(
                Heartbeat.check_id.in_(check_ids),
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
                    func.coalesce(Check.interval_seconds, DEFAULT_PERIOD_SECONDS)
                    + Heartbeat.grace_seconds,
                ),
                waiting_since=now,
                last_success=None,
                last_result_at=None,
            )
            .execution_options(synchronize_session=False)
        )
