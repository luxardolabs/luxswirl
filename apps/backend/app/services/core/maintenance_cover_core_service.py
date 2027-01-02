"""
Maintenance cover - which checks and agents the maintenance windows cover.

A window covers the checks and agents it names and those with one of its tags. An
agent it covers takes with it every check that agent runs: wholly one that runs there
alone, in part one that others run too (a replicate check), whose results from
elsewhere still speak. With `include_dependents`, it covers whatever depends on a check
it wholly covers, at any distance.

Asked with the moments that matter (now, and when a result was measured), so that no
statement is spent on a window that is open at none of them.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime, time, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.dependency_chain import DependencyLinks
from app.core.maintenance_schedule import WindowSchedule
from app.core.telemetry import spanned
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.maintenance_window_crud import MaintenanceWindowCRUD
from app.models.check_result_model import CheckResult
from app.models.enum_model import Weekday
from app.models.maintenance_window_model import MaintenanceWindow
from app.schemas.maintenance_cover_schema import (
    Cover,
    CoverRow,
    HeldBy,
    Reach,
    WindowRow,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService


def schedule_of(window: MaintenanceWindow) -> WindowSchedule:
    """When a stored window is open."""
    if not window.is_weekly:
        return WindowSchedule(
            starts_at=window.starts_at,
            ends_at=window.ends_at,
            time_zone=window.time_zone,
        )
    return WindowSchedule(
        days=tuple(Weekday(day) for day in window.days),
        start_time=time.fromisoformat(window.start_time or "00:00"),
        duration=timedelta(minutes=window.duration_minutes or 0),
        time_zone=window.time_zone,
        ended_at=window.ended_at,
    )


class MaintenanceCoverCoreService:
    """Works out what windows cover."""

    @staticmethod
    @spanned()
    async def cover(
        db: AsyncSession,
        moments: Collection[datetime],
        check_ids: Collection[UUID] | None = None,
        agent_ids: Collection[UUID] = (),
    ) -> Cover:
        """What the windows open between the first and the last of `moments` cover: of
        `check_ids` and the agents that run them, with `agent_ids`, or of every check
        and agent. One statement while no window is."""
        if not moments:
            return Cover()
        since, until = min(moments), max(moments)
        rows = [
            window
            for window in await MaintenanceWindowCRUD.list_between(db, since, until)
            if schedule_of(window).openings(since, until)
        ]
        if not rows:
            return Cover()
        windows = await MaintenanceCoverCoreService.window_rows(db, rows)
        reach, runners = await MaintenanceCoverCoreService._reach(
            db, windows, check_ids, agent_ids=agent_ids
        )
        return Cover({window.id: window for window in windows}, reach, runners)

    @staticmethod
    def of_result(
        cover: Cover | None, check_result: CheckResult, *, as_measured: bool
    ) -> tuple[HeldBy | None, frozenset[UUID]]:
        """The maintenance window that holds what this result has to tell, and, when
        none covers the whole check, the other agents of it that one covers."""
        if not cover:
            return None, frozenset()
        now = utc_now()
        behind = timedelta(seconds=check_result.agent.clock_behind_seconds or 0)
        measured = min(check_result.timestamp + behind, now)
        held = cover.holds_result(
            check_result.check_id,
            check_result.agent_id,
            (now, measured) if as_measured else (now,),
        )
        if held is not None and held.agent_id is None:
            return held, frozenset()
        return held, cover.away(check_result.check_id, now) - {check_result.agent_id}

    @staticmethod
    @spanned()
    async def runners(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, list[UUID]]:
        """The agents that run each of these checks now."""
        return await MaintenanceCoverCoreService._runners(
            db, await MaintenanceWindowCRUD.cover_rows(db, check_ids)
        )

    @staticmethod
    @spanned()
    async def window_rows(
        db: AsyncSession, windows: Sequence[MaintenanceWindow]
    ) -> list[WindowRow]:
        """The windows with what each names."""
        ids = [window.id for window in windows]
        checks = await MaintenanceWindowCRUD.named_checks(db, ids)
        agents = await MaintenanceWindowCRUD.named_agents(db, ids)
        return [
            WindowRow(
                id=window.id,
                name=window.name,
                schedule=schedule_of(window),
                tags=frozenset(window.tags),
                check_ids=frozenset(checks.get(window.id, ())),
                agent_ids=frozenset(agents.get(window.id, ())),
                include_dependents=window.include_dependents,
            )
            for window in windows
        ]

    @staticmethod
    @spanned()
    async def reach(
        db: AsyncSession, windows: Sequence[WindowRow]
    ) -> tuple[Mapping[UUID, Reach], set[UUID]]:
        """What each window covers, open or not, and which checks are enabled."""
        if not windows:
            return {}, set()
        rows = await MaintenanceWindowCRUD.cover_rows(db)
        reach, _ = await MaintenanceCoverCoreService._reach(db, windows, None, rows)
        return reach, {row.id for row in rows.values() if row.enabled}

    @staticmethod
    @spanned()
    async def _reach(
        db: AsyncSession,
        windows: Sequence[WindowRow],
        check_ids: Collection[UUID] | None,
        rows: Mapping[UUID, CoverRow] | None = None,
        *,
        agent_ids: Collection[UUID] = (),
    ) -> tuple[dict[UUID, Reach], dict[UUID, list[UUID]]]:
        """What each window covers of these checks, and the agents that run each."""
        wanted = check_ids
        if check_ids and any(window.include_dependents for window in windows):
            wanted = await MaintenanceCoverCoreService._with_ancestors(db, check_ids)
        if rows is None:
            rows = await MaintenanceWindowCRUD.cover_rows(db, wanted)
        runners = await MaintenanceCoverCoreService._runners(db, rows)
        asked = (
            None
            if check_ids is None
            else {agent for running in runners.values() for agent in running}.union(
                agent_ids
            )
        )
        agent_tags = await MaintenanceWindowCRUD.agent_tags(db, asked)
        links = DependencyLinks(
            {row.id: row.depends_on for row in rows.values() if row.depends_on}
        )
        return {
            window.id: MaintenanceCoverCoreService._reach_of(
                window, rows, runners, agent_tags, links
            )
            for window in windows
        }, runners

    @staticmethod
    @spanned()
    async def _with_ancestors(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """These checks, and all that they depend on."""
        if len(check_ids) == 1:
            return {
                *check_ids,
                *await CheckDependencyCRUD.ancestor_ids(db, next(iter(check_ids))),
            }
        links = await CheckDependencyCRUD.links(db)
        return {
            each
            for check_id in check_ids
            for each in (check_id, *links.ancestors(check_id))
        }

    @staticmethod
    @spanned()
    async def _runners(
        db: AsyncSession, rows: Mapping[UUID, CoverRow]
    ) -> dict[UUID, list[UUID]]:
        """The agents that run each check now."""
        placed = [row.id for row in rows.values() if row.placed]
        placement = (
            await AgentAssignmentCoreService.placement(db, placed) if placed else {}
        )
        return {
            row.id: placement.get(row.id, []) if row.placed else [row.agent_id]
            for row in rows.values()
        }

    @staticmethod
    def _reach_of(
        window: WindowRow,
        rows: Mapping[UUID, CoverRow],
        runners: Mapping[UUID, Sequence[UUID]],
        agent_tags: Mapping[UUID, Iterable[str]],
        links: DependencyLinks,
    ) -> Reach:
        agents = {
            agent_id
            for agent_id, tags in agent_tags.items()
            if agent_id in window.agent_ids or not window.tags.isdisjoint(tags)
        }
        whole: set[UUID] = set()
        in_part: set[UUID] = set()
        for row in rows.values():
            running = runners[row.id]
            theirs = sum(agent_id in agents for agent_id in running)
            if (
                row.id in window.check_ids
                or not window.tags.isdisjoint(row.tags)
                or (theirs and theirs == len(running))
            ):
                whole.add(row.id)
            elif theirs:
                in_part.add(row.id)
        if window.include_dependents:
            whole |= links.descendants(whole)
        return Reach(frozenset(whole), frozenset(in_part - whole), frozenset(agents))
