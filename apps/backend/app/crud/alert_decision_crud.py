"""
Alert decision CRUD - the queue of results awaiting their alert decisions,
and each check's decision cursor.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import delete, exists, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionCursor, AlertDecisionQueue
from app.models.check_result_model import CheckResult

# The first key of the two-key advisory locks that keep one check's alert
# decisions to one transaction at a time (the second is the check's key,
# `AlertDecisionCoreService.decision_lock_key`). Any constant works: the
# two-key space does not overlap the one-key space other advisory locks use.
_ALERT_DECISION_LOCK_CLASS = 1_826_301_558


class LateResult(NamedTuple):
    """The newest of a check's late results in one report, as it is queued."""

    timestamp: datetime
    # The oldest of them.
    late_from: datetime
    # When it is decided if no newer result has arrived.
    due_at: datetime


class AlertDecisionCRUD:
    """Database queries for the alert decision queue and cursors."""

    @staticmethod
    async def enqueue(db: AsyncSession, keys: Sequence[tuple[UUID, datetime]]) -> None:
        """Queue these results' `(check_id, timestamp)` keys for their alert
        decisions; a key already queued is left as it is.

        Inserted in key order, so two reports queueing the same results never
        wait on each other in a cycle.
        """
        if not keys:
            return
        rows = [
            {"check_id": check_id, "result_timestamp": timestamp}
            for check_id, timestamp in sorted(set(keys))
        ]
        await db.execute(
            pg_insert(AlertDecisionQueue).values(rows).on_conflict_do_nothing()
        )

    @staticmethod
    async def enqueue_late(
        db: AsyncSession, late: Collection[tuple[UUID, LateResult]]
    ) -> None:
        """Queue each check's newest late result, in key order as `enqueue`."""
        if not late:
            return
        rows = [
            {
                "check_id": check_id,
                "result_timestamp": each.timestamp,
                "late_from": each.late_from,
                "due_at": each.due_at,
            }
            for check_id, each in sorted(late)
        ]
        await db.execute(
            pg_insert(AlertDecisionQueue).values(rows).on_conflict_do_nothing()
        )

    @staticmethod
    async def late_queued(db: AsyncSession, check_id: UUID) -> list[LateResult]:
        """A check's queued late results, oldest first."""
        queue = AlertDecisionQueue
        result = await db.execute(
            select(queue.result_timestamp, queue.late_from, queue.due_at)
            .where(
                queue.check_id == check_id,
                queue.due_at.is_not(None),
            )
            .order_by(queue.result_timestamp)
        )
        return [
            LateResult(timestamp, late_from, due_at)
            for timestamp, late_from, due_at in result.all()
            if late_from is not None and due_at is not None
        ]

    @staticmethod
    async def begin_late_at(
        db: AsyncSession, check_id: UUID, timestamp: datetime, late_from: datetime
    ) -> None:
        """Move where the late results a queued one is the newest of begin."""
        await db.execute(
            update(AlertDecisionQueue)
            .where(
                AlertDecisionQueue.check_id == check_id,
                AlertDecisionQueue.result_timestamp == timestamp,
            )
            .values(late_from=late_from)
        )

    @staticmethod
    async def checks_with_queued(
        db: AsyncSession, limit: int, now: datetime | None = None
    ) -> list[UUID]:
        """Up to `limit` checks with queued results to decide, the longest waiting
        first; one whose every queued result still waits for a newer one (`due_at`
        after `now`, the database's time by default) is left out.

        Read from the queue's primary key alone, one probe per check with
        queued results however many each has: the distinct checks are walked
        one key at a time (a recursive skip over the index), and each one's
        oldest entry to decide is the first index entry under it past those
        that wait (one per report that brought late results).
        """
        queue = AlertDecisionQueue
        anchor = (
            select(queue.check_id)
            .order_by(queue.check_id)
            .limit(1)
            .cte("queued_checks", recursive=True)
        )
        following = (
            select(queue.check_id)
            .where(queue.check_id > anchor.c.check_id)
            .order_by(queue.check_id)
            .limit(1)
            .scalar_subquery()
        )
        walk = anchor.union_all(select(following).where(anchor.c.check_id.is_not(None)))
        oldest = (
            select(queue.result_timestamp)
            .where(
                queue.check_id == walk.c.check_id,
                or_(queue.due_at.is_(None), queue.due_at <= (now or func.now())),
            )
            .order_by(queue.result_timestamp)
            .limit(1)
            .scalar_subquery()
        )
        result = await db.execute(
            select(walk.c.check_id)
            .where(walk.c.check_id.is_not(None), oldest.is_not(None))
            .order_by(oldest)
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def try_lock_check(db: AsyncSession, key: int) -> bool:
        """Take the transaction's advisory lock on a check's alert decisions
        without waiting; whether it was had."""
        result = await db.execute(
            select(func.pg_try_advisory_xact_lock(_ALERT_DECISION_LOCK_CLASS, key))
        )
        return bool(result.scalar_one())

    @staticmethod
    async def queued_for_check(
        db: AsyncSession,
        check_id: UUID,
        limit: int,
        *,
        waiting: Collection[datetime] = (),
    ) -> list[datetime]:
        """The oldest `limit` queued result timestamps of a check, oldest first,
        but those in `waiting`."""
        result = await db.execute(
            select(AlertDecisionQueue.result_timestamp)
            .where(
                AlertDecisionQueue.check_id == check_id,
                AlertDecisionQueue.result_timestamp.not_in(list(waiting)),
            )
            .order_by(AlertDecisionQueue.result_timestamp)
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def newest_queued_of(
        db: AsyncSession, check_id: UUID, agent_ids: Collection[UUID]
    ) -> datetime | None:
        """The newest queued result timestamp of a check among the results of
        `agent_ids`, or None when they have none queued."""
        newest: datetime | None = await db.scalar(
            select(func.max(AlertDecisionQueue.result_timestamp))
            .join(
                CheckResult,
                (CheckResult.check_id == AlertDecisionQueue.check_id)
                & (CheckResult.timestamp == AlertDecisionQueue.result_timestamp),
            )
            .where(
                AlertDecisionQueue.check_id == check_id,
                CheckResult.agent_id.in_(list(agent_ids)),
            )
        )
        return newest

    @staticmethod
    async def decided_by_agent(
        db: AsyncSession, check_id: UUID, agent_ids: Collection[UUID]
    ) -> dict[UUID, datetime]:
        """How far each of `agent_ids` has had its results of the check decided:
        its newest stored result that is not queued. An agent with none is left
        out. One statement, a backward index probe per agent past the results
        it has queued."""
        if not agent_ids:
            return {}
        newest = (
            select(CheckResult.timestamp)
            .where(
                CheckResult.agent_id == Agent.id,
                CheckResult.check_id == check_id,
                ~exists().where(
                    AlertDecisionQueue.check_id == CheckResult.check_id,
                    AlertDecisionQueue.result_timestamp == CheckResult.timestamp,
                ),
            )
            .order_by(CheckResult.timestamp.desc())
            .limit(1)
            .lateral("newest_decided")
        )
        result = await db.execute(
            select(Agent.id, newest.c.timestamp)
            .select_from(Agent)
            .join(newest, true())
            .where(Agent.id.in_(list(agent_ids)))
        )
        return dict(result.all())

    @staticmethod
    async def get_cursor(db: AsyncSession, check_id: UUID) -> datetime | None:
        """The newest decided result's timestamp among the agents that run the
        check, or None when none has been decided."""
        result = await db.execute(
            select(AlertDecisionCursor.decided_through).where(
                AlertDecisionCursor.check_id == check_id
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def dequeue(
        db: AsyncSession, check_id: UUID, timestamps: Collection[datetime]
    ) -> None:
        """Remove these results of a check from the queue, and no other: one
        stored meanwhile, whatever its timestamp, stays queued."""
        await db.execute(
            delete(AlertDecisionQueue).where(
                AlertDecisionQueue.check_id == check_id,
                AlertDecisionQueue.result_timestamp.in_(list(timestamps)),
            )
        )

    @staticmethod
    async def clear_queue(db: AsyncSession, check_id: UUID) -> int:
        """Remove every queued result of a check; how many."""
        removed = await db.execute(
            delete(AlertDecisionQueue)
            .where(AlertDecisionQueue.check_id == check_id)
            .returning(AlertDecisionQueue.result_timestamp)
        )
        return len(removed.all())

    @staticmethod
    async def move_cursor(db: AsyncSession, check_id: UUID, through: datetime) -> None:
        """Move a check's cursor to `through`, never back."""
        insert = pg_insert(AlertDecisionCursor).values(
            check_id=check_id, decided_through=through
        )
        await db.execute(
            insert.on_conflict_do_update(
                index_elements=[AlertDecisionCursor.check_id],
                set_={
                    "decided_through": func.greatest(
                        AlertDecisionCursor.decided_through,
                        insert.excluded.decided_through,
                    )
                },
            )
        )
