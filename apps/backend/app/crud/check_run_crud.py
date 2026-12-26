"""
Check run CRUD - database queries for runs someone asked for.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckRunStatus

# The first key of the advisory lock an ask of an agent takes.
_CHECK_RUN_LOCK_CLASS = 1_826_301_572

_OPEN = (CheckRunStatus.WAITING, CheckRunStatus.RUNNING)


class CheckRunCRUD:
    """Database queries for check runs."""

    @staticmethod
    async def add(db: AsyncSession, run: CheckRun) -> CheckRun:
        db.add(run)
        await db.flush()
        return run

    @staticmethod
    async def get(db: AsyncSession, run_id: UUID) -> CheckRun | None:
        """The run as stored now, whatever the session holds of it."""
        return await db.scalar(
            select(CheckRun)
            .where(CheckRun.id == run_id)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def hold_asks(db: AsyncSession, agent_id: UUID) -> None:
        """Keep the asks of one agent one at a time until the transaction ends."""
        await db.execute(
            select(
                func.pg_advisory_xact_lock(
                    _CHECK_RUN_LOCK_CLASS, func.hashtext(str(agent_id))
                )
            )
        )

    @staticmethod
    async def count_open(
        db: AsyncSession, agent_id: UUID, user_id: UUID, now: datetime
    ) -> tuple[int, int]:
        """How many runs the agent has yet to answer, and how many of them the user
        asked for."""
        row = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(CheckRun.requested_by == user_id),
                ).where(
                    CheckRun.agent_id == agent_id,
                    CheckRun.status.in_(_OPEN),
                    CheckRun.expires_at > now,
                )
            )
        ).one()
        return int(row[0]), int(row[1])

    @staticmethod
    async def any_waiting(db: AsyncSession, agent_id: UUID, now: datetime) -> bool:
        """Whether a run waits for the agent to ask for it."""
        return bool(
            await db.scalar(
                select(
                    select(CheckRun.id)
                    .where(
                        CheckRun.agent_id == agent_id,
                        CheckRun.status == CheckRunStatus.WAITING,
                        CheckRun.expires_at > now,
                    )
                    .exists()
                )
            )
        )

    @staticmethod
    async def lock_waiting(
        db: AsyncSession, agent_id: UUID, now: datetime, limit: int
    ) -> Sequence[CheckRun]:
        """The agent's oldest `limit` waiting runs, held; one another transaction
        holds is left to it. The caller holds the agent's row first."""
        rows = await db.scalars(
            select(CheckRun)
            .where(
                CheckRun.agent_id == agent_id,
                CheckRun.status == CheckRunStatus.WAITING,
                CheckRun.expires_at > now,
            )
            .order_by(CheckRun.requested_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return rows.all()

    @staticmethod
    async def save(db: AsyncSession) -> None:
        """Write what changed of the runs held."""
        await db.flush()

    @staticmethod
    async def finish(
        db: AsyncSession,
        run_id: UUID,
        now: datetime,
        *,
        result: dict[str, Any] | None,
        error: str | None,
        will_retry: bool,
    ) -> bool:
        """Give a running run its result, or the reason it has none; whether it was
        still running. A second answer changes nothing."""
        ended = await db.execute(
            update(CheckRun)
            .where(
                CheckRun.id == run_id,
                CheckRun.status == CheckRunStatus.RUNNING,
                CheckRun.expires_at > now,
            )
            .values(
                status=(
                    CheckRunStatus.FAILED if result is None else CheckRunStatus.FINISHED
                ),
                result=result,
                error=error,
                will_retry=will_retry,
                finished_at=now,
            )
            .returning(CheckRun.id)
            .execution_options(synchronize_session=False)
        )
        return ended.scalar_one_or_none() is not None

    @staticmethod
    async def fail_open_for_agent(
        db: AsyncSession, agent_id: UUID, now: datetime, error: str
    ) -> None:
        """Fail every run the agent has yet to answer. The caller holds its row."""
        await db.execute(
            update(CheckRun)
            .where(CheckRun.agent_id == agent_id, CheckRun.status.in_(_OPEN))
            .values(
                status=CheckRunStatus.FAILED, error=error, finished_at=now, body=None
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def forget(
        db: AsyncSession, *, expired_before: datetime, ended_before: datetime
    ) -> int:
        """Clear the body of each run no agent took in time, and delete each that
        ended, or was given up, before `ended_before`; how many were deleted."""
        await db.execute(
            update(CheckRun)
            .where(CheckRun.body.is_not(None), CheckRun.expires_at <= expired_before)
            .values(body=None)
            .execution_options(synchronize_session=False)
        )
        deleted = await db.execute(
            delete(CheckRun)
            .where(
                func.coalesce(CheckRun.finished_at, CheckRun.expires_at) < ended_before
            )
            .returning(CheckRun.id)
            .execution_options(synchronize_session=False)
        )
        return len(deleted.all())
