"""Alerting word worker - works out whether the server could tell anybody of an outage.

Single asyncio task launched in main.py lifespan. It keeps the answer in memory
(`app/core/alerting_word.py`) for the agents that watch the server, by the rule of the
alive call (`AliveCallCoreService.why_not`). Apart from the scheduler and from the alive
call, whose own waits must not make the answer old.
"""

import asyncio

from app.background._ending import end_worker
from app.core import alerting_word
from app.core.datetime_utils import utc_now
from app.db import worker_session
from app.services.core.alive_call_core_service import AliveCallCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.alerting_word_worker")

_worker_task: asyncio.Task[None] | None = None
LOOK_SECONDS = 30.0
# The longest one round may take: past it, what is known grows old.
ROUND_SECONDS = 20.0


async def work_out() -> None:
    """One round: ask, and keep the answer.

    Raises:
        TimeoutError: The database held it up for `ROUND_SECONDS`.
    """
    async with asyncio.timeout(ROUND_SECONDS), worker_session() as db:
        reasons = await AliveCallCoreService.why_not(db, utc_now())
    alerting_word.note(reasons)


async def _alerting_word_loop() -> None:
    """Main worker loop. Runs until cancelled."""
    logger.info("Alerting word worker started")
    alerting_word.start()
    waits = 0.0
    while True:
        try:
            await asyncio.sleep(waits)
            waits = LOOK_SECONDS
            await work_out()
        except asyncio.CancelledError:
            logger.info("Alerting word worker cancelled")
            break
        except Exception:
            logger.exception("Cannot find out whether alerts are being sent")


def start_alerting_word_worker() -> None:
    """Start the loop (once)."""
    global _worker_task
    if _worker_task is not None and not _worker_task.done():
        logger.warning("Alerting word worker already running")
        return
    _worker_task = asyncio.create_task(
        _alerting_word_loop(), name="alerting_word_worker"
    )


async def stop_alerting_word_worker() -> None:
    """Stop the loop."""
    global _worker_task
    if _worker_task is None:
        return
    await end_worker(_worker_task, "alerting_word")
    _worker_task = None
    logger.info("Alerting word worker stopped")
