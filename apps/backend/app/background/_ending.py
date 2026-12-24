"""How a stop ends a background worker: cancelled, and waited for only so long."""

import asyncio

from app.shared.logger import get_logger

logger = get_logger("luxswirl.background.ending")

# How long a stop waits for one worker it cancelled. The workers end side by side,
# so this is what all of them take of the ten seconds Docker gives the server.
STOP_WORKER_SECONDS = 1.5


async def end_worker(task: asyncio.Task[None], worker: str) -> None:
    """Cancel `task` and wait for it to end, up to `STOP_WORKER_SECONDS`.

    One that outlasts that is left behind: whatever it was doing was not
    committed, so the next start finds it as it was. Never raises for the
    worker's sake: the rest of the stop goes on.
    """
    task.cancel()
    _, outlasting = await asyncio.wait({task}, timeout=STOP_WORKER_SECONDS)
    if outlasting:
        logger.warning(
            "Background worker outlasted the stop; left behind",
            extra={"worker": worker},
        )
        return
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error(
            "Background worker had failed", exc_info=error, extra={"worker": worker}
        )
