"""
Cleanup job functions for the LuxSwirl scheduler.

Each cleanup function delegates to its corresponding CRUD module — no
direct database access in this service. Artifacts and notification logs are
kept for as long as their retention settings say; nothing else deletes them.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException
from app.crud.agent_crud import AgentCRUD
from app.crud.artifact_crud import ArtifactCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.job_crud import JobCRUD
from app.crud.maintenance_window_crud import MaintenanceHoldCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.scheduler_crud import JobExecutionCRUD
from app.crud.session_crud import SessionCRUD
from app.db import worker_session
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.scheduler.cleanup")


async def cleanup_old_job_executions(days_to_keep: int = 90) -> dict[str, Any]:
    """Delete job execution records older than N days."""
    async with worker_session() as db:
        cutoff = utc_now() - timedelta(days=days_to_keep)
        deleted = await JobExecutionCRUD.delete_before(db, cutoff)
        logger.info(
            "Cleaned up old job executions",
            extra={"deleted": deleted, "days_to_keep": days_to_keep},
        )
        return {"deleted": deleted, "days_to_keep": days_to_keep}


async def cleanup_notification_logs() -> dict[str, Any]:
    """Delete notification logs older than `database.notification_logs_retention_days`,
    keeping the rows an open episode is judged against
    (`NotificationLogCRUD.delete_older_than`).

    0 keeps every log.
    """
    async with worker_session() as db:
        days_to_keep = await SettingsCoreService.get_setting(
            db, "database.notification_logs_retention_days", 90
        )
        if days_to_keep <= 0:
            return {"deleted": 0, "days_to_keep": days_to_keep}
        cutoff = utc_now() - timedelta(days=days_to_keep)
        deleted = await NotificationLogCRUD.delete_older_than(db, cutoff)
        # What maintenance windows held is read beside them.
        await MaintenanceHoldCRUD.delete_released_before(db, cutoff)
        logger.info(
            "Cleaned up old notification logs",
            extra={"deleted": deleted, "days_to_keep": days_to_keep},
        )
        return {"deleted": deleted, "days_to_keep": days_to_keep}


async def _owners_of_shared_checks(
    db: AsyncSession, stale_ids: Collection[UUID]
) -> set[UUID]:
    """Which of the stale agents own a replicate or distribute check whose selector
    reaches an active agent that is not stale: deleting its owner would delete the
    check, and its results, from under the agents that run it. A disabled check
    counts: enabled again, it would run there."""
    placed = await CheckCRUD.list_placed_of_agents(db, stale_ids)
    if not placed:
        return set()
    live = [
        agent
        for agent in await AgentCRUD.list_active_unloaded(db)
        if agent.id not in set(stale_ids)
    ]
    return {
        agent_id
        for agent_id, selector in placed
        if AgentAssignmentCoreService.filter_agents_by_selector(live, selector)
    }


async def delete_stale_agents(db: AsyncSession, cutoff: datetime) -> int | None:
    """Delete the agents silent since `cutoff`, held ones kept
    (`AgentCRUD.lock_stale_agents`), and those owning a check another agent still
    runs (`_owners_of_shared_checks`); the number deleted. One agent delete at a
    time (`CheckCRUD.hold_bulk_check_writes`), as a delete by hand; the agents are
    locked before their jobs, which are failed, pending ones too, since nothing
    will run them. While another such write holds the lock past the wait a
    transaction is allowed, or the dependencies of the checks change meanwhile,
    nothing is deleted and the answer is None: the next run tries again. The checks
    of other agents that depend on a deleted one move up."""
    # swallowed-exceptions: a chain changed while the locks were taken, which nothing was changed for; the next run reads it again, and the caller warns
    try:
        async with db.begin_nested():
            return await _delete_stale_agents(db, cutoff)
    except CheckBusyException:
        return None


async def _delete_stale_agents(db: AsyncSession, cutoff: datetime) -> int | None:
    """`delete_stale_agents`, in its savepoint."""
    if not await CheckCRUD.hold_bulk_check_writes(db):
        return None
    stale_checks = await CheckCRUD.ids_of_agents(
        db, await AgentCRUD.list_stale_ids(db, cutoff)
    )
    # What the dependents of their checks move up to, held before their checks.
    moves_to = await CheckDependencyCoreService.hold_where_dependents_go(
        db, stale_checks
    )
    stale_ids = locked_ids = await AgentCRUD.lock_stale_agents(db, cutoff)
    locked = await CheckCRUD.ids_of_agents(db, stale_ids)
    kept = await _owners_of_shared_checks(db, stale_ids)
    stale_ids = [agent_id for agent_id in stale_ids if agent_id not in kept]
    # A kept agent's checks are locked too, so one is as good to move to.
    deleted = await CheckCRUD.ids_of_agents(db, stale_ids)
    await CheckDependencyCoreService.move_dependents_up(db, deleted, moves_to | locked)
    await JobCRUD.fail_open_for_agents(db, stale_ids, pending_too=True)
    await CheckDependencyCoreService.move_agents_up(
        db, deleted, moves_to | locked, leaving=stale_ids, locked=locked_ids
    )
    return await AgentCRUD.delete_by_ids(db, stale_ids)


async def cleanup_stale_agents(inactive_days: int = 30) -> dict[str, Any]:
    """Remove agents that haven't reported in N days (cascades to checks/results).

    One that owns a check a live agent still runs is `kept`, and named, until the
    check is moved to another agent or deleted."""
    async with worker_session() as db:
        cutoff = utc_now() - timedelta(days=inactive_days)
        stale_names = await AgentCRUD.get_stale_agent_names(db, cutoff)
        if stale_names:
            outcome = await delete_stale_agents(db, cutoff)
            if outcome is None:
                logger.warning(
                    "Stale-agent cleanup skipped: a bulk check write is running",
                    extra={"inactive_days": inactive_days},
                )
                return {
                    "deleted": 0,
                    "inactive_days": inactive_days,
                    "agents": [],
                    "kept": [],
                    "errors": ["skipped: a bulk check write is running"],
                }
            deleted = outcome
            kept = await AgentCRUD.get_stale_agent_names(db, cutoff)
            stale_names = [name for name in stale_names if name not in kept]
            logger.info(
                "Cleaned up stale agents",
                extra={
                    "deleted": deleted,
                    "inactive_days": inactive_days,
                    "agents": stale_names,
                    "kept": kept,
                },
            )
        else:
            deleted = 0
            kept = []
        return {
            "deleted": deleted,
            "inactive_days": inactive_days,
            "agents": stale_names,
            "kept": kept,
        }


async def cleanup_check_artifacts() -> dict[str, Any]:
    """Delete check artifacts older than `database.artifacts_retention_days`."""
    async with worker_session() as db:
        days_to_keep = await SettingsCoreService.get_setting(
            db, "database.artifacts_retention_days", 30
        )
        cutoff = utc_now() - timedelta(days=days_to_keep)
        deleted = await ArtifactCRUD.delete_older_than(db, cutoff)
        logger.info(
            "Cleaned up old check artifacts",
            extra={"deleted": deleted, "days_to_keep": days_to_keep},
        )
        return {"deleted": deleted, "days_to_keep": days_to_keep}


async def cleanup_old_sessions(days_to_keep: int = 7) -> dict[str, Any]:
    """Delete expired user sessions older than N days."""
    async with worker_session() as db:
        cutoff = utc_now() - timedelta(days=days_to_keep)
        deleted = await SessionCRUD.delete_expired_before(db, cutoff)
        logger.info(
            "Cleaned up old sessions",
            extra={"deleted": deleted, "days_to_keep": days_to_keep},
        )
        return {"deleted": deleted, "days_to_keep": days_to_keep}
