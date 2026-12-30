"""
Platform problem CRUD - what is wrong with LuxSwirl itself, and the rows that say so.
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import and_, case, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.agent_model import Agent
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.enum_model import (
    AgentApprovalStatus,
    NotificationStatus,
    PlatformProblemKind,
)
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.models.platform_problem_model import PlatformProblem
from app.models.scheduler_model import JobConfiguration
from app.schemas.platform_health_schema import AGENT_KINDS, POLICIES_KEY

# When a delivery ended; one still tried, or from before that was recorded, when it was
# decided.
_ENDED_AT = func.coalesce(NotificationLog.delivered_at, NotificationLog.sent_at)
_RECEIVED = or_(
    NotificationLog.status == NotificationStatus.SENT, NotificationLog.reached.is_(True)
)
# More than are decided for one provider while an earlier one is still tried.
_NEWEST_RECEIVED = 200
_AWAITING = (
    NotificationStatus.PENDING,
    NotificationStatus.SENDING,
    NotificationStatus.RETRYING,
)


class FailedSends(NamedTuple):
    """A provider's sends that failed since one last arrived."""

    sends: int
    first_at: datetime
    error: str | None


class WaitingRow(NamedTuple):
    """The row of a queue that has waited longest, and since when."""

    key: str
    since: datetime


class PlatformProblemCRUD:
    """Database queries for the problems of LuxSwirl's own."""

    # ── The problems ─────────────────────────────────────────────────────────

    @staticmethod
    async def going_on(db: AsyncSession) -> Sequence[PlatformProblem]:
        """Every problem that is not over, told of or not yet."""
        # unbounded-reads: at most one a kind and an agent, provider or job
        rows = await db.scalars(
            select(PlatformProblem)
            .where(PlatformProblem.ended_at.is_(None))
            .order_by(PlatformProblem.began_at, PlatformProblem.id)
        )
        return rows.all()

    @staticmethod
    async def ended_since(
        db: AsyncSession, since: datetime, *, limit: int
    ) -> Sequence[PlatformProblem]:
        """The problems over since `since`, the last over first."""
        rows = await db.scalars(
            select(PlatformProblem)
            .where(
                PlatformProblem.ended_at >= since,
                PlatformProblem.opened_at.is_not(None),
            )
            .order_by(PlatformProblem.ended_at.desc(), PlatformProblem.id)
            .limit(limit)
        )
        return rows.all()

    @staticmethod
    async def get(db: AsyncSession, problem_id: UUID) -> PlatformProblem | None:
        return await db.get(PlatformProblem, problem_id)

    @staticmethod
    async def add(db: AsyncSession, problem: PlatformProblem) -> None:
        db.add(problem)
        await db.flush()

    @staticmethod
    async def save(db: AsyncSession) -> None:
        """Write the changed fields of the problems the session holds."""
        await db.flush()

    @staticmethod
    async def forget(db: AsyncSession, problem: PlatformProblem) -> None:
        """Delete a problem that was over before anybody was to be told of it."""
        await db.delete(problem)
        await db.flush()

    @staticmethod
    async def snooze(
        db: AsyncSession, problem_id: UUID, until: datetime | None
    ) -> PlatformProblem | None:
        """Set, or with None clear, the snooze of a problem that goes on, and read it;
        None when there is none."""
        found: PlatformProblem | None = await db.scalar(
            update(PlatformProblem)
            .where(
                PlatformProblem.id == problem_id,
                PlatformProblem.ended_at.is_(None),
                PlatformProblem.opened_at.is_not(None),
            )
            .values(snoozed_until=until)
            .returning(PlatformProblem)
            .execution_options(populate_existing=True)
        )
        return found

    @staticmethod
    async def delete_over_before(db: AsyncSession, cutoff: datetime) -> int:
        """Delete the problems over before `cutoff`; how many."""
        gone = await db.scalars(
            delete(PlatformProblem)
            .where(PlatformProblem.ended_at < cutoff)
            .returning(PlatformProblem.id)
        )
        return len(gone.all())

    # ── What tells of one ────────────────────────────────────────────────────

    @staticmethod
    async def active_agents(db: AsyncSession) -> Sequence[Agent]:
        """The agents admitted now, but the server's own."""
        # unbounded-reads: the install's agents, read whole at each pass as the silence pass reads them
        rows = await db.scalars(
            select(Agent)
            .where(
                Agent.approval_status == AgentApprovalStatus.ACTIVE,
                Agent.is_server.is_(False),
            )
            .order_by(Agent.agent_name, Agent.id)
        )
        return rows.all()

    @staticmethod
    async def enabled_providers(db: AsyncSession) -> Sequence[NotificationProvider]:
        # unbounded-reads: operator-defined providers
        rows = await db.scalars(
            select(NotificationProvider)
            .where(NotificationProvider.is_enabled.is_(True))
            .order_by(NotificationProvider.friendly_name, NotificationProvider.id)
        )
        return rows.all()

    @staticmethod
    async def failing_provider(
        db: AsyncSession, provider_id: UUID, *, since: datetime | None
    ) -> PlatformProblem | None:
        """The provider's own problem, when it goes on and began after `since`, the last
        time somebody received a notification of the provider's."""
        query = select(PlatformProblem).where(
            PlatformProblem.kind == PlatformProblemKind.PROVIDER_FAILING,
            PlatformProblem.subject_key == str(provider_id),
            PlatformProblem.opened_at.is_not(None),
            PlatformProblem.ended_at.is_(None),
        )
        if since is not None:
            query = query.where(PlatformProblem.began_at > since)
        found: PlatformProblem | None = await db.scalar(query)
        return found

    @staticmethod
    async def is_watched(
        db: AsyncSession, kind: PlatformProblemKind | None, subject_key: str
    ) -> bool:
        """Whether what a problem is about is still there and switched on: an agent
        held out or deleted, a provider switched off or a job a person stopped is not."""
        if kind in AGENT_KINDS:
            query = select(Agent.id).where(
                Agent.id == UUID(subject_key),
                Agent.approval_status == AgentApprovalStatus.ACTIVE,
            )
        elif kind == PlatformProblemKind.PROVIDER_FAILING:
            query = select(NotificationProvider.id).where(
                NotificationProvider.id == UUID(subject_key),
                NotificationProvider.is_enabled.is_(True),
            )
        elif kind == PlatformProblemKind.JOB_FAILING and subject_key != POLICIES_KEY:
            query = select(JobConfiguration.id).where(
                JobConfiguration.job_key == subject_key,
                JobConfiguration.enabled.is_(True),
            )
        else:
            return True
        return await db.scalar(query) is not None

    @staticmethod
    async def last_received_at(db: AsyncSession, provider_id: UUID) -> datetime | None:
        """When somebody last received a notification of the provider's, or may have."""
        # Of the newest decided, which the index orders: one decided before others can
        # have got through after them, on a later try.
        newest = (
            select(_ENDED_AT.label("ended_at"))
            .where(NotificationLog.notification_provider_id == provider_id, _RECEIVED)
            .order_by(NotificationLog.sent_at.desc())
            .limit(_NEWEST_RECEIVED)
            .subquery()
        )
        found: datetime | None = await db.scalar(select(func.max(newest.c.ended_at)))
        return found

    @staticmethod
    async def failed_sends(
        db: AsyncSession,
        provider_id: UUID,
        *,
        after: datetime | None,
        since: datetime | None,
        tried_often: int,
    ) -> FailedSends | None:
        """The provider's sends that failed for good after `after`, with those that
        failed `tried_often` times or more and are to be tried again, are being tried, or
        were given up (a snooze, a deleted check); None when there is none. One that was
        never tried (a payload no release could read) says nothing of the provider, and
        neither does one somebody received, or one a maintenance window holds back."""
        waits = (NotificationStatus.PENDING, NotificationStatus.RETRYING)
        failed = and_(
            NotificationLog.notification_provider_id == provider_id,
            NotificationLog.reached.is_not(True),
            or_(
                NotificationLog.held_by.is_(None), NotificationLog.status.not_in(waits)
            ),
            or_(
                and_(
                    NotificationLog.status == NotificationStatus.FAILED,
                    NotificationLog.attempts > 0,
                ),
                and_(
                    NotificationLog.status.in_(
                        (NotificationStatus.RETRYING, NotificationStatus.SUPPRESSED)
                    ),
                    NotificationLog.attempts >= tried_often,
                ),
                and_(
                    # The attempt under way is counted, and has not failed yet.
                    NotificationLog.status == NotificationStatus.SENDING,
                    NotificationLog.attempts > tried_often,
                ),
            ),
        )
        if since is not None:
            failed = and_(failed, NotificationLog.sent_at >= since)
        if after is not None:
            failed = and_(
                failed,
                # Of one that did not fail for good, when it last failed is not kept: it
                # says nothing unless it was decided after somebody received another.
                case(
                    (
                        NotificationLog.status == NotificationStatus.FAILED,
                        after < _ENDED_AT,
                    ),
                    else_=NotificationLog.sent_at > after,
                ),
            )
        row = (
            await db.execute(
                select(func.count(), func.min(NotificationLog.sent_at)).where(failed)
            )
        ).one()
        if not row[0]:
            return None
        error: str | None = await db.scalar(
            select(NotificationLog.error_message)
            # What a suppressed one says is why it was given up.
            .where(failed, NotificationLog.status != NotificationStatus.SUPPRESSED)
            .order_by(NotificationLog.sent_at.desc())
            .limit(1)
        )
        return FailedSends(int(row[0]), row[1], error)

    @staticmethod
    async def jobs(db: AsyncSession) -> Sequence[JobConfiguration]:
        # unbounded-reads: the scheduler's jobs, a fixed list the code ships
        rows = await db.scalars(
            select(JobConfiguration).order_by(JobConfiguration.display_name)
        )
        return rows.all()

    @staticmethod
    async def oldest_undecided(db: AsyncSession) -> WaitingRow | None:
        """The queued result measured first of those that wait for no other: a late one
        waits for its agent's rest on purpose."""
        row = (
            await db.execute(
                select(AlertDecisionQueue.check_id, AlertDecisionQueue.result_timestamp)
                .where(AlertDecisionQueue.agent_id.is_(None))
                .order_by(
                    AlertDecisionQueue.result_timestamp, AlertDecisionQueue.check_id
                )
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        return WaitingRow(f"{row[0]} {row[1].isoformat()}", row[1])

    @staticmethod
    async def longest_due(
        db: AsyncSession, now: datetime, by: timedelta
    ) -> WaitingRow | None:
        """The notification due longest of those due for `by` or more: to be tried, or
        claimed by a worker that never came back. One that waits for an earlier one of
        its own is not due."""
        earlier = aliased(NotificationLog)
        due_at = func.coalesce(
            NotificationLog.lease_expires_at, NotificationLog.next_attempt_at
        )
        row = (
            await db.execute(
                select(NotificationLog.id, due_at)
                .where(
                    NotificationLog.status.in_(_AWAITING),
                    due_at <= now - by,
                    ~exists().where(
                        earlier.alert_id == NotificationLog.alert_id,
                        earlier.notification_provider_id
                        == NotificationLog.notification_provider_id,
                        earlier.check_id.is_not_distinct_from(NotificationLog.check_id),
                        earlier.agent_id.is_not_distinct_from(NotificationLog.agent_id),
                        earlier.platform_problem_id.is_not_distinct_from(
                            NotificationLog.platform_problem_id
                        ),
                        earlier.status.in_(_AWAITING),
                        earlier.decision_seq < NotificationLog.decision_seq,
                    ),
                )
                .order_by(due_at, NotificationLog.decision_seq)
                .limit(1)
            )
        ).first()
        return None if row is None else WaitingRow(str(row[0]), row[1])

    @staticmethod
    async def told_through(
        db: AsyncSession, alert_id: UUID, problem_id: UUID
    ) -> set[UUID]:
        """The providers the alert has said anything through about the problem."""
        # unbounded-reads: at most the alert's providers
        rows = await db.scalars(
            select(NotificationLog.notification_provider_id)
            .where(
                NotificationLog.alert_id == alert_id,
                NotificationLog.platform_problem_id == problem_id,
            )
            .distinct()
        )
        return set(rows.all())

    @staticmethod
    async def last_ended_at(
        db: AsyncSession, kind: PlatformProblemKind, subject_key: str
    ) -> datetime | None:
        """When the subject's last problem of this kind was over."""
        found: datetime | None = await db.scalar(
            select(func.max(PlatformProblem.ended_at)).where(
                PlatformProblem.kind == kind,
                PlatformProblem.subject_key == subject_key,
            )
        )
        return found

    @staticmethod
    async def last_words(
        db: AsyncSession, alert_id: UUID, problem_ids: Collection[UUID]
    ) -> dict[UUID, NotificationLog]:
        """The alert's newest notification about each of these problems."""
        if not problem_ids:
            return {}
        newer = aliased(NotificationLog)
        rows = await db.scalars(
            select(NotificationLog).where(
                NotificationLog.alert_id == alert_id,
                NotificationLog.platform_problem_id.in_(list(problem_ids)),
                ~exists().where(
                    newer.alert_id == alert_id,
                    newer.platform_problem_id == NotificationLog.platform_problem_id,
                    newer.decision_seq > NotificationLog.decision_seq,
                ),
            )
        )
        return {
            row.platform_problem_id: row
            for row in rows.all()
            if row.platform_problem_id is not None
        }
