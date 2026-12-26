"""
What database maintenance does at each start, whatever the scheduler's next run.

Hours an hourly retention once under 90 days dropped are read from raw results until
they are rebuilt, so the rebuild does not wait for the maintenance cycle, which the
scheduler job `database_maintenance` runs (`DatabaseMaintenanceCoreService`).
"""

import asyncio

from app.background._ending import end_worker
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.db_maintenance")

# Task handle
_rebuild_task: asyncio.Task[None] | None = None


async def _rebuild_hourly_gaps() -> None:
    try:
        await DatabaseMaintenanceCoreService.rebuild_hourly_gaps()
    # swallowed-exceptions: the next cycle tries again.
    except Exception:
        logger.exception("Error rebuilding hours of the hourly aggregate")


def start_hourly_rebuild_task() -> asyncio.Task[None]:
    """Start the rebuild; its task ends when it has nothing left to do."""
    global _rebuild_task

    if _rebuild_task is None:
        _rebuild_task = asyncio.create_task(_rebuild_hourly_gaps())
    return _rebuild_task


async def stop_hourly_rebuild_task() -> None:
    """End the rebuild, if it still runs."""
    global _rebuild_task

    if _rebuild_task is None:
        return
    await end_worker(_rebuild_task, "hourly_rebuild")
    _rebuild_task = None
    logger.info("Hourly rebuild stopped")
