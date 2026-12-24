"""
Job purge background task.

Periodically fails the jobs an agent never reported on, and removes expired jobs, MCP tool calls and admin API calls past the
audit retention, and the ids of results refused as stamped ahead past the
lost-results window, from the database.
"""

import asyncio
import contextlib

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import FUTURE_REFUSAL_PURGE_BATCH
from app.core.config import settings
from app.db import worker_session
from app.services.core.api_audit_core_service import ApiAuditCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.mcp_audit_core_service import MCPAuditCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.job_purge")

# Task handle
_purge_task: asyncio.Task[None] | None = None


async def purge_expired_once(db: AsyncSession) -> None:
    """Expired jobs, and MCP tool calls and admin API calls past the audit
    retention, purged on `db`. The caller owns the transaction."""
    deleted_count = await JobCoreService.purge_expired_jobs(db)
    if deleted_count > 0:
        logger.info(
            "Purged expired jobs",
            extra={"deleted_count": deleted_count},
        )
    audit_count = await MCPAuditCoreService.purge_expired(db)
    if audit_count > 0:
        logger.info(
            "Purged MCP tool calls past retention",
            extra={"deleted_count": audit_count},
        )
    api_count = await ApiAuditCoreService.purge_expired(db)
    if api_count > 0:
        logger.info(
            "Purged admin API calls past retention",
            extra={"deleted_count": api_count},
        )


async def purge_expired_future_refusals() -> int:
    """Forget the ids of results refused as stamped ahead past the lost-results
    window, a bounded batch per transaction until one comes back short; how
    many were forgotten. Apart from `purge_expired_once`, so however many ids
    one agent left, neither purge ever holds the other back."""
    total = 0
    while True:
        async with worker_session() as db:
            batch = await CheckResultCoreService.purge_expired_future_refusals(db)
        total += batch
        if batch < FUTURE_REFUSAL_PURGE_BATCH:
            break
    if total > 0:
        logger.info(
            "Purged refused future result ids past the lost-results window",
            extra={"deleted_count": total},
        )
    return total


async def purge_pass() -> None:
    """One whole purge pass: the overdue jobs failed, the jobs and audit purge in
    one transaction, then the refused ids in batches of their own. A failure in
    one is logged and the others still run."""
    try:
        async with worker_session() as db:
            await JobCoreService.fail_overdue_jobs(db)
    # swallowed-exceptions: daemon pass — logged, retried at the next interval.
    except Exception:
        logger.exception("Error failing overdue jobs")
    try:
        async with worker_session() as db:
            await purge_expired_once(db)
    # swallowed-exceptions: daemon pass — the refused-id purge below must still
    # run when this one fails; the loop runs both again at the next interval.
    except Exception:
        logger.exception("Error purging expired jobs and audit calls")
    try:
        await purge_expired_future_refusals()
    # swallowed-exceptions: daemon pass — logged, retried at the next interval.
    except Exception:
        logger.exception("Error purging refused future result ids")


async def _job_purge_loop() -> None:
    """Background task loop to purge expired jobs."""
    interval_hours = settings.server.job_purge_interval_hours
    logger.info(
        "Job purge task started",
        extra={"interval_hours": interval_hours},
    )

    while True:
        try:
            # Wait for interval
            await asyncio.sleep(interval_hours * 3600)  # Convert hours to seconds

            await purge_pass()

        except asyncio.CancelledError:
            logger.info("Job purge task cancelled")
            break
        # swallowed-exceptions: daemon loop — one transient DB error must not
        # kill the purge task for the life of the process.
        except Exception:
            logger.exception("Error in job purge task")
            # Continue running despite errors


def start_job_purge_task() -> asyncio.Task[None]:
    """
    Start the job purge background task.

    Returns:
        Task handle for the background task
    """
    global _purge_task

    if _purge_task is not None:
        logger.warning("Job purge task already running")
        return _purge_task

    _purge_task = asyncio.create_task(_job_purge_loop())
    logger.info("Job purge background task started")

    return _purge_task


async def stop_job_purge_task() -> None:
    """Stop the job purge background task."""
    global _purge_task

    if _purge_task is None:
        return

    logger.info("Stopping job purge task")
    _purge_task.cancel()

    with contextlib.suppress(asyncio.CancelledError):
        await _purge_task

    _purge_task = None
    logger.info("Job purge task stopped")
