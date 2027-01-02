"""
What database maintenance does at each start, whatever the scheduler's next run.

Hours an hourly retention once under 90 days dropped are read from raw results until
they are rebuilt, so the rebuild does not wait for the maintenance cycle, which the
scheduler job `database_maintenance` runs (`DatabaseMaintenanceCoreService`).
"""

import asyncio

from sqlalchemy.exc import DBAPIError

from app.background._ending import end_worker
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.db_maintenance")

# PostgreSQL's lock_not_available: TimescaleDB lets one refresh of an aggregate run.
_LOCK_NOT_AVAILABLE = "55P03"
# Ten minutes in all.
_TRIES = 21
_BETWEEN_TRIES_SECONDS = 30.0

# Task handle
_rebuild_task: asyncio.Task[None] | None = None


def _is_held(error: BaseException) -> bool:
    """Whether another refresh of the aggregate kept this one from it."""
    return (
        isinstance(error, DBAPIError)
        and getattr(error.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE
    )


async def _rebuild_hourly_gaps() -> None:
    """Rebuild them, trying again while TimescaleDB refreshes the aggregate itself: its
    policy runs at once where this start made it."""
    for tries_left in reversed(range(_TRIES)):
        try:
            await DatabaseMaintenanceCoreService.rebuild_hourly_gaps()
            return
        # swallowed-exceptions: tried again here while held, else by the next cycle.
        except Exception as error:
            if not (tries_left and _is_held(error)):
                logger.exception("Error rebuilding hours of the hourly aggregate")
                return
        await asyncio.sleep(_BETWEEN_TRIES_SECONDS)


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
