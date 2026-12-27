"""Alive call worker - says to an address outside that the server is alive.

Single asyncio task launched in main.py lifespan, beside the alert workers and apart
from the scheduler, whose death must stop the calls. It looks every `_LOOK_SECONDS`
whether a call is due and whether the server may make it (`AliveCallCoreService`). Of
several server processes, one makes each call.
"""

import asyncio

from app.background._ending import end_worker
from app.services.core.alive_call_core_service import AliveCallCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.alive_call_worker")

_worker_task: asyncio.Task[None] | None = None
_LOOK_SECONDS = 15.0


async def _alive_call_loop() -> None:
    """Main worker loop. Runs until cancelled."""
    logger.info("Alive call worker started")
    while True:
        try:
            # First the wait: the passes it asks after have just started.
            await asyncio.sleep(_LOOK_SECONDS)
            await AliveCallCoreService.call_when_due()
        except asyncio.CancelledError:
            logger.info("Alive call worker cancelled")
            break
        except Exception:
            logger.exception("Alive call not made")


def start_alive_call_worker() -> None:
    """Start the loop (once)."""
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        logger.warning("Alive call worker already running")
        return
    _worker_task = asyncio.create_task(_alive_call_loop(), name="alive_call_worker")


async def stop_alive_call_worker() -> None:
    """Stop the loop."""
    global _worker_task
    if _worker_task is None:
        return
    await end_worker(_worker_task, "alive_call")
    _worker_task = None
    logger.info("Alive call worker stopped")
