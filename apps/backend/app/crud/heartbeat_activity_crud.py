"""
Heartbeat activity CRUD - the calls of heartbeats' jobs, and their runs.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import DateTime, and_, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.sql import ColumnElement

from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.enum_model import HeartbeatCallKind, HeartbeatRunState
from app.models.heartbeat_call_model import HeartbeatCallRow
from app.models.heartbeat_model import Heartbeat
from app.models.heartbeat_run_model import HeartbeatRun

# The most runs past their limit that one pass takes; the next takes the rest.
_MAX_OVERRUN = 500

_GOING_ON = HeartbeatRun.state == HeartbeatRunState.RUNNING


def within_its_run(now: datetime) -> ColumnElement[bool]:
    """Whether a heartbeat's call is waited for past its deadline: a run that began
    before that is still within the limit for one run."""
    return (
        select(HeartbeatRun.id)
        .where(
            HeartbeatRun.check_id == Heartbeat.check_id,
            _GOING_ON,
            HeartbeatRun.overran_at.is_(None),
            HeartbeatRun.ends_by >= now,
            HeartbeatRun.started_at <= Heartbeat.due_at,
        )
        .correlate(Heartbeat)
        .exists()
    )


def is_late(now: datetime) -> ColumnElement[bool]:
    """Whether a heartbeat, up so far, is late: its call is due, still within its grace,
    and no run is going on that began since its last one. A job that is started by a
    schedule is due as it starts, and is late only when it has not. `Heartbeat.is_late`
    is the same of a row that is read."""
    running = (
        select(HeartbeatRun.id)
        .where(
            HeartbeatRun.check_id == Heartbeat.check_id,
            _GOING_ON,
            HeartbeatRun.started_at >= Heartbeat.waiting_since,
        )
        .correlate(Heartbeat)
        .exists()
    )
    grace = func.make_interval(0, 0, 0, 0, 0, 0, Heartbeat.grace_seconds)
    return and_(
        Heartbeat.last_success.is_(True),
        Heartbeat.due_at - grace < literal(now, DateTime(timezone=True)),
        ~running,
    )


class HeartbeatActivityCRUD:
    """Database queries for the calls and runs of heartbeats."""

    # ── Calls ───────────────────────────────────────────────────────────────

    @staticmethod
    async def add_call(
        db: AsyncSession, call: HeartbeatCallRow, *, kept: int, text_bytes: int
    ) -> None:
        """Store a call, and drop what its heartbeat has past the newest `kept` calls
        and past the newest `text_bytes` of their texts."""
        db.add(call)
        await db.flush()
        newest = (HeartbeatCallRow.called_at.desc(), HeartbeatCallRow.id)
        of_check = HeartbeatCallRow.check_id == call.check_id
        await db.execute(
            delete(HeartbeatCallRow)
            .where(
                HeartbeatCallRow.id.in_(
                    select(HeartbeatCallRow.id)
                    .where(of_check)
                    .order_by(*newest)
                    .offset(kept)
                )
            )
            .execution_options(synchronize_session=False)
        )
        if call.text is None:
            return
        sizes = (
            select(
                HeartbeatCallRow.id,
                func.sum(func.octet_length(HeartbeatCallRow.text))
                .over(order_by=newest)
                .label("up_to_here"),
            )
            .where(of_check, HeartbeatCallRow.text.is_not(None))
            .subquery("sizes")
        )
        await db.execute(
            update(HeartbeatCallRow)
            .where(
                HeartbeatCallRow.id.in_(
                    select(sizes.c.id).where(sizes.c.up_to_here > text_bytes)
                )
            )
            .values(text=None)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def list_calls(
        db: AsyncSession,
        check_id: UUID,
        *,
        kind: HeartbeatCallKind | None,
        skip: int,
        limit: int,
    ) -> tuple[list[tuple[HeartbeatCallRow, bool]], int]:
        """A page of the heartbeat's calls, the newest first, each with whether its
        text is kept, which is not read; and how many there are."""
        clauses = [HeartbeatCallRow.check_id == check_id]
        if kind is not None:
            clauses.append(HeartbeatCallRow.kind == kind)
        total = await db.scalar(select(func.count(HeartbeatCallRow.id)).where(*clauses))
        rows = await db.execute(
            select(HeartbeatCallRow, HeartbeatCallRow.text.is_not(None))
            .options(
                load_only(
                    *(
                        getattr(HeartbeatCallRow, column.key)
                        for column in HeartbeatCallRow.__table__.columns
                        if column.key != "text"
                    )
                )
            )
            .where(*clauses)
            .order_by(HeartbeatCallRow.called_at.desc(), HeartbeatCallRow.id)
            .offset(skip)
            .limit(limit)
        )
        return [(call, has_text) for call, has_text in rows], total or 0

    @staticmethod
    async def newest_calls(
        db: AsyncSession, check_id: UUID, limit: int
    ) -> list[HeartbeatCallRow]:
        """The heartbeat's newest calls, their texts included."""
        rows = await db.scalars(
            select(HeartbeatCallRow)
            .where(HeartbeatCallRow.check_id == check_id)
            .order_by(HeartbeatCallRow.called_at.desc(), HeartbeatCallRow.id)
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(rows)

    @staticmethod
    async def get_call(
        db: AsyncSession, check_id: UUID, call_id: UUID
    ) -> HeartbeatCallRow | None:
        """One call, only through its own heartbeat, as stored now."""
        return await db.scalar(
            select(HeartbeatCallRow)
            .where(
                HeartbeatCallRow.id == call_id, HeartbeatCallRow.check_id == check_id
            )
            .execution_options(populate_existing=True)
        )

    # ── Runs ────────────────────────────────────────────────────────────────

    @staticmethod
    async def add_run(db: AsyncSession, run: HeartbeatRun, *, kept: int) -> None:
        """Store a run, and drop what its heartbeat has past the newest `kept`."""
        db.add(run)
        await db.flush()
        await db.execute(
            delete(HeartbeatRun)
            .where(
                HeartbeatRun.id.in_(
                    select(HeartbeatRun.id)
                    .where(HeartbeatRun.check_id == run.check_id)
                    .order_by(HeartbeatRun.started_at.desc(), HeartbeatRun.id)
                    .offset(kept)
                )
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def save_run(db: AsyncSession, run: HeartbeatRun) -> None:
        db.add(run)
        await db.flush()

    @staticmethod
    async def get_run(db: AsyncSession, run_id: UUID) -> HeartbeatRun | None:
        """One run as stored now."""
        return await db.get(HeartbeatRun, run_id, populate_existing=True)

    @staticmethod
    async def going_on(
        db: AsyncSession, check_id: UUID, run_id: UUID | None
    ) -> HeartbeatRun | None:
        """The newest run going on with that id of the job's, or with none."""
        return await db.scalar(
            select(HeartbeatRun)
            .where(
                HeartbeatRun.check_id == check_id,
                _GOING_ON,
                HeartbeatRun.run_id == run_id
                if run_id is not None
                else HeartbeatRun.run_id.is_(None),
            )
            .order_by(HeartbeatRun.started_at.desc())
            .limit(1)
        )

    @staticmethod
    async def newest_going_on(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> dict[UUID, HeartbeatRun]:
        """The run going on that began last, of each heartbeat that has one."""
        if not check_ids:
            return {}
        rows = await db.scalars(
            select(HeartbeatRun)
            .ext(distinct_on(HeartbeatRun.check_id))
            .where(HeartbeatRun.check_id.in_(check_ids), _GOING_ON)
            .order_by(HeartbeatRun.check_id, HeartbeatRun.started_at.desc())
            .execution_options(populate_existing=True)
        )
        return {run.check_id: run for run in rows}

    @staticmethod
    async def waits_for_a_run(db: AsyncSession, check_id: UUID, now: datetime) -> bool:
        """`within_its_run`, of one heartbeat."""
        return bool(
            await db.scalar(
                select(within_its_run(now))
                .select_from(Heartbeat)
                .where(Heartbeat.check_id == check_id)
            )
        )

    @staticmethod
    async def late_of(db: AsyncSession, check_ids: Sequence[UUID]) -> set[UUID]:
        """Those of `check_ids` that are late heartbeats (`is_late`)."""
        if not check_ids:
            return set()
        late = await db.scalars(
            select(Heartbeat.check_id).where(
                Heartbeat.check_id.in_(check_ids), is_late(utc_now())
            )
        )
        return set(late)

    @staticmethod
    async def has_runs(db: AsyncSession, check_id: UUID) -> bool:
        """Whether the job ever said when it started."""
        return bool(
            await db.scalar(
                select(
                    select(HeartbeatRun.id)
                    .where(HeartbeatRun.check_id == check_id)
                    .exists()
                )
            )
        )

    @staticmethod
    async def lose(
        db: AsyncSession,
        check_id: UUID,
        *,
        without_id: bool,
        before: datetime,
    ) -> None:
        """Give up on the runs whose end was never heard: with `without_id` those with
        no id of the job's, since the last start counts, and every one that began
        `before`."""
        gone = HeartbeatRun.started_at < before
        if without_id:
            gone |= HeartbeatRun.run_id.is_(None)
        await db.execute(
            update(HeartbeatRun)
            .where(HeartbeatRun.check_id == check_id, _GOING_ON, gone)
            .values(state=HeartbeatRunState.LOST)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def lose_of_disabled(db: AsyncSession, check_ids: Sequence[UUID]) -> None:
        """Give up on the runs of those of `check_ids` that are disabled, about to be
        enabled: they began in a time nothing was asked of them."""
        if not check_ids:
            return
        await db.execute(
            update(HeartbeatRun)
            .where(
                HeartbeatRun.check_id.in_(check_ids),
                _GOING_ON,
                HeartbeatRun.check_id == Check.id,
                Check.enabled.is_(False),
            )
            .values(state=HeartbeatRunState.LOST)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def hold_to_limit(
        db: AsyncSession,
        check_id: UUID,
        limit: timedelta | None,
        *,
        not_before: datetime,
    ) -> None:
        """Hold the runs going on to a new limit, none of them past it before
        `not_before`."""
        ends_by = (
            None
            if limit is None
            else func.greatest(HeartbeatRun.started_at + limit, not_before)
        )
        await db.execute(
            update(HeartbeatRun)
            .where(
                HeartbeatRun.check_id == check_id,
                _GOING_ON,
                HeartbeatRun.overran_at.is_(None),
            )
            .values(ends_by=ends_by)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def overrun(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[tuple[UUID, UUID]]:
        """The runs past their limit that nobody was told of, each with its enabled
        heartbeat, the longest first. Only those that began since `started_at`: the
        end of an earlier one may have come while the server was down."""
        rows = await db.execute(
            select(HeartbeatRun.id, HeartbeatRun.check_id)
            .join(
                Check, and_(Check.id == HeartbeatRun.check_id, Check.enabled.is_(True))
            )
            .where(
                _GOING_ON,
                HeartbeatRun.overran_at.is_(None),
                HeartbeatRun.ends_by < now,
                HeartbeatRun.started_at >= started_at,
            )
            .order_by(HeartbeatRun.ends_by)
            .limit(_MAX_OVERRUN)
        )
        return [(run_id, check_id) for run_id, check_id in rows]

    @staticmethod
    async def times_of_good_runs(
        db: AsyncSession, check_id: UUID, *, before: datetime, limit: int
    ) -> list[float]:
        """How long the newest good runs took that began `before`, in seconds; not
        one that passed its limit."""
        rows = await db.execute(
            select(HeartbeatRun.started_at, HeartbeatRun.ended_at)
            .where(
                HeartbeatRun.check_id == check_id,
                HeartbeatRun.state == HeartbeatRunState.SUCCEEDED,
                HeartbeatRun.overran_at.is_(None),
                HeartbeatRun.started_at < before,
                HeartbeatRun.ended_at.is_not(None),
            )
            .order_by(HeartbeatRun.started_at.desc())
            .limit(limit)
        )
        return [
            (ended - started).total_seconds()
            for started, ended in rows
            if ended is not None
        ]

    @staticmethod
    async def list_runs(
        db: AsyncSession, check_id: UUID, *, skip: int, limit: int
    ) -> tuple[list[HeartbeatRun], int]:
        """A page of the heartbeat's runs, the newest first, and how many there are."""
        of_check = HeartbeatRun.check_id == check_id
        total = await db.scalar(select(func.count(HeartbeatRun.id)).where(of_check))
        rows = await db.scalars(
            select(HeartbeatRun)
            .where(of_check)
            .order_by(HeartbeatRun.started_at.desc(), HeartbeatRun.id)
            .offset(skip)
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(rows), total or 0
