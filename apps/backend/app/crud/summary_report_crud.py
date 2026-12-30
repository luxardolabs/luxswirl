"""
Summary report CRUD - the reports that go out by email, and each one made.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import NotificationStatus
from app.models.summary_report_model import SummaryReport, SummaryReportSend

# Serializes the writes that add a report, so their limit is counted whole.
_REPORTS_LOCK_KEY = 4_102_666_054

_WAITING = (NotificationStatus.PENDING, NotificationStatus.RETRYING)
_ON_ITS_WAY = (*_WAITING, NotificationStatus.SENDING)


class SummaryReportCRUD:
    """Database queries for summary reports."""

    # ── The reports ──────────────────────────────────────────────────────────

    @staticmethod
    async def hold_limit(db: AsyncSession) -> None:
        """Have one transaction at a time add a report, until it ends."""
        await db.execute(select(func.pg_advisory_xact_lock(_REPORTS_LOCK_KEY)))

    @staticmethod
    async def list_all(db: AsyncSession) -> Sequence[SummaryReport]:
        # unbounded-reads: at most MAX_REPORTS are ever stored
        rows = await db.scalars(
            select(SummaryReport).order_by(
                func.lower(SummaryReport.name), SummaryReport.id
            )
        )
        return rows.all()

    @staticmethod
    async def get(
        db: AsyncSession, report_id: UUID, *, lock: bool = False
    ) -> SummaryReport | None:
        """The report, its row held to the end of the transaction with `lock`."""
        query = select(SummaryReport).where(SummaryReport.id == report_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        found: SummaryReport | None = await db.scalar(query)
        return found

    @staticmethod
    async def save(db: AsyncSession, report: SummaryReport) -> SummaryReport:
        db.add(report)
        await db.flush()
        await db.refresh(report)
        return report

    @staticmethod
    async def delete(db: AsyncSession, report: SummaryReport) -> None:
        await db.delete(report)
        await db.flush()

    @staticmethod
    async def due(db: AsyncSession, now: datetime) -> Sequence[SummaryReport]:
        """The reports that are on and due, the longest due first."""
        # unbounded-reads: at most MAX_REPORTS are ever stored
        rows = await db.scalars(
            select(SummaryReport)
            .where(SummaryReport.is_enabled.is_(True), SummaryReport.next_due_at <= now)
            .order_by(SummaryReport.next_due_at, SummaryReport.id)
        )
        return rows.all()

    # ── The ones made ────────────────────────────────────────────────────────

    @staticmethod
    async def last_sends(
        db: AsyncSession, report_ids: Collection[UUID]
    ) -> dict[UUID, SummaryReportSend]:
        """The newest one made of each report."""
        if not report_ids:
            return {}
        rows = await db.scalars(
            select(SummaryReportSend)
            .ext(distinct_on(SummaryReportSend.report_id))
            .where(SummaryReportSend.report_id.in_(report_ids))
            .order_by(
                SummaryReportSend.report_id,
                SummaryReportSend.made_at.desc(),
                SummaryReportSend.id,
            )
        )
        return {send.report_id: send for send in rows}

    @staticmethod
    async def is_under_way(db: AsyncSession, report_id: UUID) -> bool:
        """Whether one somebody asked for is still on its way."""
        found = await db.scalar(
            select(SummaryReportSend.id)
            .where(
                SummaryReportSend.report_id == report_id,
                SummaryReportSend.due_at.is_(None),
                SummaryReportSend.status.in_(_ON_ITS_WAY),
            )
            .limit(1)
        )
        return found is not None

    @staticmethod
    async def add_send(db: AsyncSession, send: SummaryReportSend) -> SummaryReportSend:
        db.add(send)
        await db.flush()
        await db.refresh(send)
        return send

    @staticmethod
    async def keep_newest(db: AsyncSession, report_id: UUID, count: int) -> None:
        """Delete all but the newest `count` of a report whose delivery has ended."""
        kept = (
            select(SummaryReportSend.id)
            .where(SummaryReportSend.report_id == report_id)
            .order_by(SummaryReportSend.made_at.desc(), SummaryReportSend.id)
            .limit(count)
        )
        await db.execute(
            delete(SummaryReportSend)
            .where(
                SummaryReportSend.report_id == report_id,
                SummaryReportSend.id.not_in(kept),
                SummaryReportSend.status.not_in(_ON_ITS_WAY),
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def waiting(
        db: AsyncSession, now: datetime, limit: int
    ) -> Sequence[SummaryReportSend]:
        """The ones to send now, held for their claim: due, or whose attempt was lost
        with the server that made it."""
        rows = await db.scalars(
            select(SummaryReportSend)
            .where(
                or_(
                    and_(
                        SummaryReportSend.status.in_(_WAITING),
                        SummaryReportSend.next_attempt_at <= now,
                    ),
                    and_(
                        SummaryReportSend.status == NotificationStatus.SENDING,
                        SummaryReportSend.lease_expires_at <= now,
                    ),
                )
            )
            .order_by(SummaryReportSend.next_attempt_at, SummaryReportSend.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return rows.all()

    @staticmethod
    async def flush(db: AsyncSession) -> None:
        """Write what the claim changed."""
        await db.flush()

    @staticmethod
    async def finish_attempt(
        db: AsyncSession, send_id: UUID, attempt: int, values: dict[str, Any]
    ) -> bool:
        """Record how an attempt ended, while the row is still that attempt's; False
        when it was deleted or claimed again."""
        done = await db.scalars(
            update(SummaryReportSend)
            .where(
                SummaryReportSend.id == send_id,
                SummaryReportSend.attempts == attempt,
                SummaryReportSend.status == NotificationStatus.SENDING,
            )
            .values(**values)
            .returning(SummaryReportSend.id)
            .execution_options(synchronize_session=False)
        )
        return done.first() is not None
