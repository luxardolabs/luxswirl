"""
Alert decision CRUD - the queue of results awaiting their alert decisions,
and each check's decision cursor.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import case, delete, exists, false, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.agent_model import Agent
from app.models.alert_decision_model import (
    AgentBacklog,
    AlertDecisionCursor,
    AlertDecisionQueue,
)
from app.models.check_result_model import CheckResult

# The first key of the two-key advisory locks that keep one check's alert
# decisions to one transaction at a time (the second is the check's key,
# `AlertDecisionCoreService.decision_lock_key`). Any constant works: the
# two-key space does not overlap the one-key space other advisory locks use.
_ALERT_DECISION_LOCK_CLASS = 1_826_301_558


class AgentResult(NamedTuple):
    """A queued result of an agent that was cut off."""

    timestamp: datetime
    agent_id: UUID
    # The oldest of the late results it is the newest of; None for one in time.
    late_from: datetime | None = None
    # Whether more of its agent's results are to follow, and whether a late one
    # still waits for a newer.
    more: bool = False
    settling: bool = False


class AlertDecisionCRUD:
    """Database queries for the alert decision queue and cursors."""

    @staticmethod
    async def enqueue(
        db: AsyncSession,
        keys: Sequence[tuple[UUID, datetime]],
        traces: Mapping[tuple[UUID, datetime], str] | None = None,
    ) -> None:
        """Queue these results' `(check_id, timestamp)` keys for their alert
        decisions, each with the trace it goes on with (`traces`, by key); a key
        already queued is left as it is.

        Inserted in key order, so two reports queueing the same results never
        wait on each other in a cycle.
        """
        if not keys:
            return
        rows = [
            {
                "check_id": check_id,
                "result_timestamp": timestamp,
                "traceparent": (traces or {}).get((check_id, timestamp)),
            }
            for check_id, timestamp in sorted(set(keys))
        ]
        await db.execute(
            pg_insert(AlertDecisionQueue).values(rows).on_conflict_do_nothing()
        )

    @staticmethod
    async def enqueue_of_agent(
        db: AsyncSession,
        results: Collection[tuple[UUID, AgentResult]],
        traces: Mapping[tuple[UUID, datetime], str] | None = None,
    ) -> None:
        """Queue each check's result that waits for its agent's others, in key order
        as `enqueue`."""
        if not results:
            return
        rows = [
            {
                "check_id": check_id,
                "result_timestamp": each.timestamp,
                "agent_id": each.agent_id,
                "late_from": each.late_from,
                "traceparent": (traces or {}).get((check_id, each.timestamp)),
            }
            for check_id, each in sorted(results, key=lambda row: (row[0], row[1][0]))
        ]
        await db.execute(
            pg_insert(AlertDecisionQueue).values(rows).on_conflict_do_nothing()
        )

    @staticmethod
    async def take_late(
        db: AsyncSession, agent_id: UUID, check_ids: Collection[UUID]
    ) -> dict[UUID, AgentResult]:
        """Take the late result queued for each of these checks of an agent, so a
        later one can stand for both: a check has one, however long the backlog.
        One a decision holds is passed over, never waited for."""
        queue = AlertDecisionQueue
        free = (
            select(queue.check_id, queue.result_timestamp)
            .where(
                queue.agent_id == agent_id,
                queue.check_id.in_(list(check_ids)),
                queue.late_from.is_not(None),
            )
            .with_for_update(skip_locked=True)
            .cte("free")
        )
        taken = await db.execute(
            delete(queue)
            .where(
                queue.check_id == free.c.check_id,
                queue.result_timestamp == free.c.result_timestamp,
            )
            .returning(queue.check_id, queue.result_timestamp, queue.late_from)
            .execution_options(synchronize_session=False)
        )
        late: dict[UUID, AgentResult] = {}
        for check_id, timestamp, late_from in taken.all():
            began = late_from or timestamp
            other = late.get(check_id)
            if other is not None:
                timestamp = max(timestamp, other.timestamp)
                began = min(began, other.late_from or began)
            late[check_id] = AgentResult(timestamp, agent_id, began)
        return late

    @staticmethod
    async def more_to_follow(
        db: AsyncSession,
        agent_id: UUID,
        now: datetime,
        wait: timedelta,
        most: timedelta,
    ) -> None:
        """The agent says that more is to follow: its results wait for `wait` from
        `now`, and for at most `most` since it first said so (a backlog heard of
        again after it ended, or its wait ran out, is a new one)."""
        backlog = AgentBacklog
        insert = pg_insert(backlog).values(
            agent_id=agent_id,
            since=now,
            more_until=now + wait,
            late_until=now + wait,
        )
        since = case(
            (or_(backlog.more_until.is_(None), backlog.late_until < now), now),
            else_=backlog.since,
        )
        await db.execute(
            insert.on_conflict_do_update(
                index_elements=[backlog.agent_id],
                set_={
                    "since": since,
                    "more_until": func.least(insert.excluded.more_until, since + most),
                    "late_until": insert.excluded.late_until,
                },
            )
        )

    @staticmethod
    async def all_sent(
        db: AsyncSession, agent_id: UUID, now: datetime, wait: timedelta, *, late: bool
    ) -> None:
        """The agent says that nothing more is to follow: its results in time are
        decided now, and its newest late one of a check waits for `wait` for a newer
        one, from the report that ended the backlog or brought it (`late`)."""
        backlog = AgentBacklog
        if late:
            insert = pg_insert(backlog).values(
                agent_id=agent_id, since=now, more_until=None, late_until=now + wait
            )
            await db.execute(
                insert.on_conflict_do_update(
                    index_elements=[backlog.agent_id],
                    set_={"more_until": None, "late_until": insert.excluded.late_until},
                )
            )
            return
        await db.execute(
            update(backlog)
            .where(backlog.agent_id == agent_id, backlog.more_until.is_not(None))
            .values(more_until=None, late_until=now + wait)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def of_agents(
        db: AsyncSession, check_id: UUID, now: datetime
    ) -> list[AgentResult]:
        """A check's queued results of agents that were cut off, oldest first, each
        with what its agent last said, all as of one moment."""
        queue, backlog = AlertDecisionQueue, AgentBacklog
        result = await db.execute(
            select(
                queue.result_timestamp,
                queue.agent_id,
                queue.late_from,
                func.coalesce(backlog.more_until > now, false()),
                func.coalesce(backlog.late_until > now, false()),
            )
            .outerjoin(backlog, backlog.agent_id == queue.agent_id)
            .where(queue.check_id == check_id, queue.agent_id.is_not(None))
            .order_by(queue.result_timestamp)
        )
        return [
            AgentResult(timestamp, agent_id, late_from, more, settling)
            for timestamp, agent_id, late_from, more, settling in result.all()
            if agent_id is not None
        ]

    @staticmethod
    async def checks_with_queued(
        db: AsyncSession, limit: int, now: datetime | None = None
    ) -> list[UUID]:
        """Up to `limit` checks with queued results to decide, the longest waiting
        first; one whose every queued result waits for its agent's others at `now`
        (the database's time by default) is left out.

        Read from the queue's primary key alone, one probe per check with
        queued results however many each has: the distinct checks are walked
        one key at a time (a recursive skip over the index), and each one's
        oldest entry to decide is the first index entry under it past those
        that wait.
        """
        backlog, other = AgentBacklog, aliased(AlertDecisionQueue)
        at = now or func.now()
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
                or_(
                    queue.agent_id.is_(None),
                    # In time, and nothing more of its agent's to follow.
                    queue.late_from.is_(None)
                    & ~exists().where(
                        backlog.agent_id == queue.agent_id, backlog.more_until > at
                    ),
                    # Late, and no agent's results of the check wait.
                    queue.late_from.is_not(None)
                    & ~exists().where(
                        other.check_id == queue.check_id,
                        backlog.agent_id == other.agent_id,
                        or_(
                            backlog.more_until > at,
                            other.late_from.is_not(None) & (backlog.late_until > at),
                        ),
                    ),
                ),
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
        db: AsyncSession, check_id: UUID, limit: int
    ) -> list[datetime]:
        """The oldest `limit` queued result timestamps of a check, oldest first, but
        those of agents that were cut off (`of_agents`)."""
        result = await db.execute(
            select(AlertDecisionQueue.result_timestamp)
            .where(
                AlertDecisionQueue.check_id == check_id,
                AlertDecisionQueue.agent_id.is_(None),
            )
            .order_by(AlertDecisionQueue.result_timestamp)
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def traces_of(
        db: AsyncSession, check_id: UUID, timestamps: Collection[datetime]
    ) -> dict[datetime, str]:
        """The traces these queued results of a check go on with, by timestamp."""
        result = await db.execute(
            select(
                AlertDecisionQueue.result_timestamp, AlertDecisionQueue.traceparent
            ).where(
                AlertDecisionQueue.check_id == check_id,
                AlertDecisionQueue.result_timestamp.in_(list(timestamps)),
                AlertDecisionQueue.traceparent.is_not(None),
            )
        )
        return {at: trace for at, trace in result.all() if trace is not None}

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
