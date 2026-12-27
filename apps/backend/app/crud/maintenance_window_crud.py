"""
Maintenance window CRUD - the windows, what they name, and what they held.
"""

from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, Table, and_, case, delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    AgentApprovalStatus,
    AlertTriggerType,
    AssignmentMode,
    CheckType,
    MaintenanceWindowKind,
)
from app.models.heartbeat_model import Heartbeat
from app.models.maintenance_window_model import (
    MaintenanceHold,
    MaintenanceWindow,
    maintenance_window_agents,
    maintenance_window_checks,
)
from app.schemas.maintenance_cover_schema import CoverRow

# Serializes the writes that add a live window, so their limit is counted whole.
_WINDOWS_LOCK_KEY = 4_102_666_037


# When a hold held no more (`MaintenanceHold.ended_at`).
_HOLD_ENDED_AT = func.coalesce(
    MaintenanceHold.released_at, MaintenanceHold.uncovered_at
)


def _tags(tags: Sequence[str] | None) -> frozenset[str]:
    return frozenset(tag.strip() for tag in tags or () if tag and tag.strip())


class MaintenanceWindowCRUD:
    """Database queries for maintenance windows."""

    # ── The windows ──────────────────────────────────────────────────────────

    @staticmethod
    def _live(now: datetime) -> ColumnElement[bool]:
        return or_(
            MaintenanceWindow.kind == MaintenanceWindowKind.WEEKLY,
            MaintenanceWindow.ends_at > now,
        )

    @staticmethod
    async def hold_limit(db: AsyncSession) -> None:
        """Have one transaction at a time add a live window, until it ends."""
        await db.execute(select(func.pg_advisory_xact_lock(_WINDOWS_LOCK_KEY)))

    @staticmethod
    async def count_live(db: AsyncSession, now: datetime) -> int:
        return (
            await db.scalar(
                select(func.count())
                .select_from(MaintenanceWindow)
                .where(MaintenanceWindowCRUD._live(now))
            )
            or 0
        )

    @staticmethod
    async def list_live(db: AsyncSession, now: datetime) -> Sequence[MaintenanceWindow]:
        """Every window that is not over."""
        # unbounded-reads: at most MAX_LIVE_WINDOWS are ever stored
        rows = await db.scalars(
            select(MaintenanceWindow)
            .where(MaintenanceWindowCRUD._live(now))
            .order_by(MaintenanceWindow.name, MaintenanceWindow.id)
        )
        return rows.all()

    @staticmethod
    async def list_over(
        db: AsyncSession, now: datetime, *, skip: int, limit: int
    ) -> tuple[Sequence[MaintenanceWindow], int]:
        """The windows that are over, the last to end first, and how many there are."""
        over = ~MaintenanceWindowCRUD._live(now)
        total = await db.scalar(
            select(func.count()).select_from(MaintenanceWindow).where(over)
        )
        rows = await db.scalars(
            select(MaintenanceWindow)
            .where(over)
            .order_by(MaintenanceWindow.ends_at.desc(), MaintenanceWindow.id)
            .limit(limit)
            .offset(skip)
        )
        return rows.all(), total or 0

    @staticmethod
    async def list_between(
        db: AsyncSession, since: datetime, until: datetime
    ) -> Sequence[MaintenanceWindow]:
        """The windows that may be open between `since` and `until`: each weekly one,
        and the one-off ones that reach into it."""
        # unbounded-reads: which windows are open decides whether a notification is held
        rows = await db.scalars(
            select(MaintenanceWindow).where(
                or_(
                    MaintenanceWindow.kind == MaintenanceWindowKind.WEEKLY,
                    and_(
                        MaintenanceWindow.starts_at <= until,
                        MaintenanceWindow.ends_at > since,
                    ),
                )
            )
        )
        return rows.all()

    @staticmethod
    async def get(db: AsyncSession, window_id: UUID) -> MaintenanceWindow | None:
        return await db.get(MaintenanceWindow, window_id)

    @staticmethod
    async def lock(db: AsyncSession, window_id: UUID) -> MaintenanceWindow | None:
        """The window as stored now, held until the transaction ends."""
        return await db.scalar(
            select(MaintenanceWindow)
            .where(MaintenanceWindow.id == window_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def save(db: AsyncSession, window: MaintenanceWindow) -> None:
        db.add(window)
        await db.flush()
        await db.refresh(window)

    @staticmethod
    async def delete(db: AsyncSession, window: MaintenanceWindow) -> None:
        await db.delete(window)
        await db.flush()

    @staticmethod
    async def marked_version(db: AsyncSession) -> tuple[int, datetime | None]:
        """What changes whenever a window marked for the status pages is made,
        changed, unmarked or deleted."""
        row = (
            await db.execute(
                select(func.count(), func.max(MaintenanceWindow.updated_at)).where(
                    MaintenanceWindow.show_on_status_pages.is_(True)
                )
            )
        ).one()
        return row[0], row[1]

    # ── What they name ───────────────────────────────────────────────────────

    @staticmethod
    async def _named(
        db: AsyncSession, table: Table, column: str, window_ids: Collection[UUID]
    ) -> dict[UUID, set[UUID]]:
        found: dict[UUID, set[UUID]] = defaultdict(set)
        if window_ids:
            # unbounded-reads: a window names at most MAX_NAMED of each
            rows = await db.execute(
                select(table.c.window_id, table.c[column]).where(
                    table.c.window_id.in_(list(window_ids))
                )
            )
            for window_id, named in rows.all():
                found[window_id].add(named)
        return found

    @staticmethod
    async def named_checks(
        db: AsyncSession, window_ids: Collection[UUID]
    ) -> dict[UUID, set[UUID]]:
        """The checks each window names."""
        return await MaintenanceWindowCRUD._named(
            db, maintenance_window_checks, "check_id", window_ids
        )

    @staticmethod
    async def named_agents(
        db: AsyncSession, window_ids: Collection[UUID]
    ) -> dict[UUID, set[UUID]]:
        """The agents each window names."""
        return await MaintenanceWindowCRUD._named(
            db, maintenance_window_agents, "agent_id", window_ids
        )

    @staticmethod
    async def _name(
        db: AsyncSession,
        table: Table,
        column: str,
        window_id: UUID,
        named: Collection[UUID],
    ) -> None:
        await db.execute(delete(table).where(table.c.window_id == window_id))
        if named:
            await db.execute(
                insert(table),
                [{"window_id": window_id, column: each} for each in sorted(named)],
            )

    @staticmethod
    async def name_checks(
        db: AsyncSession, window_id: UUID, check_ids: Collection[UUID]
    ) -> None:
        """Have the window name exactly these checks."""
        await MaintenanceWindowCRUD._name(
            db, maintenance_window_checks, "check_id", window_id, check_ids
        )

    @staticmethod
    async def name_agents(
        db: AsyncSession, window_id: UUID, agent_ids: Collection[UUID]
    ) -> None:
        """Have the window name exactly these agents."""
        await MaintenanceWindowCRUD._name(
            db, maintenance_window_agents, "agent_id", window_id, agent_ids
        )

    # ── What they may cover ──────────────────────────────────────────────────

    @staticmethod
    async def cover_rows(
        db: AsyncSession, check_ids: Collection[UUID] | None = None
    ) -> dict[UUID, CoverRow]:
        """What of each check (each of `check_ids`, when given) says which windows
        cover it."""
        query = select(
            Check.id,
            Check.agent_id,
            Check.assignment_mode,
            Check.depends_on_check_id,
            Check.tags,
            Check.enabled,
        )
        if check_ids is not None:
            query = query.where(Check.id.in_(list(check_ids)))
        # unbounded-reads: a window's tags and agents are matched to every check
        rows = await db.execute(query)
        return {
            check_id: CoverRow(
                id=check_id,
                agent_id=agent_id,
                placed=mode != AssignmentMode.MANUAL,
                depends_on=depends_on,
                tags=_tags(tags),
                enabled=enabled,
            )
            for check_id, agent_id, mode, depends_on, tags, enabled in rows.all()
        }

    @staticmethod
    async def agent_tags(
        db: AsyncSession, agent_ids: Collection[UUID] | None = None
    ) -> dict[UUID, frozenset[str]]:
        """The tags of each agent (each of `agent_ids`, when given)."""
        query = select(Agent.id, Agent.tags).where(Agent.is_server.is_(False))
        if agent_ids is not None:
            query = query.where(Agent.id.in_(list(agent_ids)))
        # unbounded-reads: a window's tags are matched to every agent
        rows = await db.execute(query)
        return {agent_id: _tags(tags) for agent_id, tags in rows.all()}

    @staticmethod
    async def reporting_agents(
        db: AsyncSession, agent_ids: Collection[UUID], *, since: datetime
    ) -> dict[UUID, tuple[datetime | None, int | None]]:
        """Of these agents, those that may report: when each was last heard, by a
        heartbeat or by a result measured after `since`, and how often it reports. The
        server's own row, which runs no check, is not one."""
        if not agent_ids:
            return {}
        rows = await db.execute(
            select(
                Agent.id,
                func.greatest(
                    Agent.last_seen,
                    select(CheckResult.timestamp)
                    .where(
                        CheckResult.agent_id == Agent.id,
                        CheckResult.timestamp > since,
                    )
                    .order_by(CheckResult.timestamp.desc())
                    .limit(1)
                    .scalar_subquery(),
                ),
                Agent.report_interval,
            ).where(
                Agent.id.in_(list(agent_ids)),
                Agent.is_server.is_(False),
                Agent.approval_status == AgentApprovalStatus.ACTIVE,
            )
        )
        return {row[0]: (row[1], row[2]) for row in rows.all()}

    @staticmethod
    async def agent_names(
        db: AsyncSession, agent_ids: Collection[UUID]
    ) -> dict[UUID, str]:
        """What each of these agents is called."""
        if not agent_ids:
            return {}
        rows = await db.execute(
            select(
                Agent.id, func.coalesce(Agent.agent_name, Agent.hostname, "An agent")
            ).where(Agent.id.in_(list(agent_ids)))
        )
        return dict(rows.all())


class MaintenanceHoldCRUD:
    """Database queries for what the windows held."""

    @staticmethod
    async def add(db: AsyncSession, hold: MaintenanceHold) -> None:
        db.add(hold)
        await db.flush()

    @staticmethod
    async def open_of_pair(
        db: AsyncSession, alert_id: UUID, check_id: UUID | None, agent_id: UUID | None
    ) -> Sequence[MaintenanceHold]:
        """What is held of an alert about a check, or, with none, about an agent."""
        # unbounded-reads: one row for each window and agent that holds the pair
        rows = await db.scalars(
            select(MaintenanceHold).where(
                MaintenanceHold.alert_id == alert_id,
                (
                    MaintenanceHold.check_id == check_id
                    if check_id is not None
                    else and_(
                        MaintenanceHold.check_id.is_(None),
                        MaintenanceHold.agent_id == agent_id,
                    )
                ),
                MaintenanceHold.released_at.is_(None),
            )
        )
        return rows.all()

    @staticmethod
    async def open_holds(
        db: AsyncSession,
        triggers: Collection[AlertTriggerType],
        *,
        others: bool = False,
        check_ids: Collection[UUID] | None = None,
    ) -> Sequence[MaintenanceHold]:
        """What is still held of the alerts with one of `triggers`, or with any
        other; of `check_ids`, when given."""
        of_these = Alert.trigger_type.in_(list(triggers))
        query = (
            select(MaintenanceHold)
            .join(Alert, Alert.id == MaintenanceHold.alert_id)
            .where(
                MaintenanceHold.released_at.is_(None),
                func.coalesce(~of_these, True) if others else of_these,
            )
            # A deleted alert's are ended too.
            .execution_options(include_deleted=True)
        )
        if check_ids is not None:
            query = query.where(MaintenanceHold.check_id.in_(list(check_ids)))
        # unbounded-reads: each one is to be judged again once its window closes
        return (await db.scalars(query)).all()

    @staticmethod
    async def snoozed(
        db: AsyncSession, hold_ids: Collection[UUID], now: datetime
    ) -> set[UUID]:
        """Those of these whose alert is snoozed for their check."""
        if not hold_ids:
            return set()
        rows = await db.scalars(
            select(MaintenanceHold.id)
            .join(
                AlertCheckMapping,
                and_(
                    AlertCheckMapping.alert_id == MaintenanceHold.alert_id,
                    AlertCheckMapping.check_id == MaintenanceHold.check_id,
                ),
            )
            .where(
                MaintenanceHold.id.in_(list(hold_ids)),
                AlertCheckMapping.snoozed_until > now,
            )
        )
        return set(rows)

    @staticmethod
    async def spoken_for(db: AsyncSession, hold_ids: Collection[UUID]) -> set[UUID]:
        """Those of these whose check is enabled and has a result measured since it was
        last changed, by an active agent (the one covered, for a hold of one active
        agent's); for a heartbeat, whose last call or deadline still says how it is."""
        if not hold_ids:
            return set()
        covered = aliased(Agent)
        covered_runs = (
            select(covered.id)
            .where(
                covered.id == MaintenanceHold.agent_id,
                covered.approval_status == AgentApprovalStatus.ACTIVE,
            )
            .exists()
        )
        reported = (
            select(CheckResult.id)
            .join(Agent, Agent.id == CheckResult.agent_id)
            .where(
                CheckResult.check_id == Check.id,
                CheckResult.timestamp >= Check.updated_at,
                Agent.approval_status == AgentApprovalStatus.ACTIVE,
                or_(
                    MaintenanceHold.agent_id.is_(None),
                    CheckResult.agent_id == MaintenanceHold.agent_id,
                    ~covered_runs,
                ),
            )
            .exists()
        )
        called = (
            select(Heartbeat.check_id)
            .where(Heartbeat.check_id == Check.id, Heartbeat.last_success.is_not(None))
            .exists()
        )
        rows = await db.scalars(
            select(MaintenanceHold.id)
            .join(Check, Check.id == MaintenanceHold.check_id)
            .where(
                MaintenanceHold.id.in_(list(hold_ids)),
                Check.enabled.is_(True),
                case((Check.check_type == CheckType.HEARTBEAT, called), else_=reported),
            )
        )
        return set(rows)

    @staticmethod
    async def set_uncovered(
        db: AsyncSession, hold_ids: Collection[UUID], at: datetime | None
    ) -> None:
        """Note when it was first seen that no window holds these; none: one does."""
        if hold_ids:
            await db.execute(
                update(MaintenanceHold)
                .where(MaintenanceHold.id.in_(list(hold_ids)))
                .values(uncovered_at=at)
            )

    @staticmethod
    async def release(
        db: AsyncSession, hold_ids: Collection[UUID], at: datetime
    ) -> None:
        """End these."""
        if hold_ids:
            await db.execute(
                update(MaintenanceHold)
                .where(
                    MaintenanceHold.id.in_(list(hold_ids)),
                    MaintenanceHold.released_at.is_(None),
                )
                .values(released_at=at)
            )

    @staticmethod
    async def list_since(
        db: AsyncSession, since: datetime, *, limit: int
    ) -> Sequence[Row[MaintenanceHold, str, AlertTriggerType | None]]:
        """The newest `limit` still held at `since` or after, each with its alert's
        name and trigger."""
        rows = await db.execute(
            select(MaintenanceHold, Alert.name, Alert.trigger_type)
            .join(Alert, Alert.id == MaintenanceHold.alert_id)
            .where(
                or_(_HOLD_ENDED_AT.is_(None), since <= _HOLD_ENDED_AT),
            )
            .order_by(MaintenanceHold.since.desc(), MaintenanceHold.id)
            .limit(limit)
            .execution_options(include_deleted=True)
        )
        return rows.all()

    @staticmethod
    async def delete_released_before(db: AsyncSession, cutoff: datetime) -> int:
        """Delete those that ended before `cutoff`; how many."""
        gone = await db.execute(
            delete(MaintenanceHold)
            .where(cutoff > _HOLD_ENDED_AT)
            .returning(MaintenanceHold.id)
        )
        return len(gone.all())
