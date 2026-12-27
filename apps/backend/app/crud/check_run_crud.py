"""
Check run CRUD - database queries for runs someone asked for.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from app.core.datetime_utils import utc_now
from app.models.check_run_model import CheckRun
from app.models.enum_model import CheckRunStatus

# The first key of the advisory lock an ask of an agent takes.
_CHECK_RUN_LOCK_CLASS = 1_826_301_573

_OPEN = (CheckRunStatus.WAITING, CheckRunStatus.RUNNING)


def _next_of_each_user(agent_id: UUID, now: datetime) -> list[ColumnElement[bool]]:
    """What makes a run one the agent may take now: it waits, and nobody's second one
    runs beside their first, so no user holds every place the agent has for runs."""
    other = aliased(CheckRun)
    before = (
        select(other.id)
        .where(
            other.agent_id == agent_id,
            other.requested_by == CheckRun.requested_by,
            other.expires_at > now,
            (other.status == CheckRunStatus.RUNNING)
            | (
                (other.status == CheckRunStatus.WAITING)
                & (
                    tuple_(other.requested_at, other.id)
                    < tuple_(CheckRun.requested_at, CheckRun.id)
                )
            ),
        )
        .correlate(CheckRun)
    )
    return [
        CheckRun.agent_id == agent_id,
        CheckRun.status == CheckRunStatus.WAITING,
        CheckRun.expires_at > now,
        ~before.exists(),
    ]


class CheckRunCRUD:
    """Database queries for check runs."""

    @staticmethod
    async def add(db: AsyncSession, run: CheckRun) -> CheckRun:
        db.add(run)
        await db.flush()
        return run

    @staticmethod
    async def get(db: AsyncSession, run_id: UUID) -> CheckRun | None:
        """The run as stored now, whatever the session holds of it, without its body,
        which only its agent is given (`body_of`)."""
        return await db.scalar(
            select(CheckRun)
            .options(defer(CheckRun.body, raiseload=True))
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
    async def list_open(
        db: AsyncSession, agent_id: UUID, now: datetime
    ) -> Sequence[CheckRun]:
        """The runs the agent has yet to answer (at most `MAX_OPEN_RUNS`)."""
        rows = await db.scalars(
            select(CheckRun)
            .options(
                defer(CheckRun.body, raiseload=True),
                defer(CheckRun.result, raiseload=True),
            )
            .where(
                CheckRun.agent_id == agent_id,
                CheckRun.status.in_(_OPEN),
                CheckRun.expires_at > now,
            )
        )
        return rows.all()

    @staticmethod
    async def any_waiting(db: AsyncSession, agent_id: UUID) -> bool:
        """Whether a run waits that the agent may take now."""
        return bool(
            await db.scalar(
                select(
                    select(CheckRun.id)
                    .where(*_next_of_each_user(agent_id, utc_now()))
                    .exists()
                )
            )
        )

    @staticmethod
    async def lock_waiting(
        db: AsyncSession, agent_id: UUID, now: datetime, limit: int
    ) -> Sequence[CheckRun]:
        """The oldest `limit` runs the agent may take now, held, without their bodies:
        one that cannot be read is that run's failure alone (`body_of`). One another
        transaction holds is left to it. The caller holds the agent's row first."""
        rows = await db.scalars(
            select(CheckRun)
            .options(defer(CheckRun.body, raiseload=True))
            .where(*_next_of_each_user(agent_id, now))
            .order_by(CheckRun.requested_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return rows.all()

    @staticmethod
    async def body_of(db: AsyncSession, run_id: UUID) -> dict[str, Any] | None:
        """The check a run holds, decrypted.

        Raises:
            DatabaseException: It does not decrypt under the configured key.
        """
        return await db.scalar(select(CheckRun.body).where(CheckRun.id == run_id))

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
    async def fail_begun_before(
        db: AsyncSession, agent_id: UUID, begun: datetime, now: datetime, error: str
    ) -> None:
        """Fail every run the agent was handed before `begun`, when it started: the
        process that took it is gone. The caller holds its row."""
        await db.execute(
            update(CheckRun)
            .where(
                CheckRun.agent_id == agent_id,
                CheckRun.status == CheckRunStatus.RUNNING,
                CheckRun.started_at < begun,
            )
            .values(status=CheckRunStatus.FAILED, error=error, finished_at=now)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def clear_expired(db: AsyncSession, expired_before: datetime) -> None:
        """Clear the body of each run no agent took in time. Not in one transaction
        with a delete of runs: two that hold several rows, taken in either order, can
        wait for each other, as a user's or an agent's delete would."""
        await db.execute(
            update(CheckRun)
            .where(CheckRun.body.is_not(None), CheckRun.expires_at <= expired_before)
            .values(body=None)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def delete_ended(db: AsyncSession, ended_before: datetime) -> int:
        """Delete each run that ended, or was given up, before `ended_before`; how
        many were."""
        deleted = await db.execute(
            delete(CheckRun)
            .where(
                func.coalesce(CheckRun.finished_at, CheckRun.expires_at) < ended_before
            )
            .returning(CheckRun.id)
            .execution_options(synchronize_session=False)
        )
        return len(deleted.all())
