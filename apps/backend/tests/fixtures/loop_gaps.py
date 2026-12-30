"""How long the event loop is kept from its other work while a test does something."""

import asyncio
import gc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


@asynccontextmanager
async def loop_gaps() -> AsyncIterator[list[float]]:
    """The seconds between the turns the event loop gave a task that asks for one every
    10 ms, whole once the block ends.

    Python's garbage collector is held off meanwhile. A full collection stops every
    thread for as long as the process holds objects, about half a second in a worker that
    ran some thousand tests, whatever the code under test does."""
    loop = asyncio.get_running_loop()
    gaps: list[float] = []
    measuring = True

    async def ticker() -> None:
        last = loop.time()
        while measuring:
            await asyncio.sleep(0.01)
            now = loop.time()
            gaps.append(now - last)
            last = now

    collecting = gc.isenabled()
    gc.disable()
    ticks = asyncio.create_task(ticker())
    try:
        yield gaps
    finally:
        measuring = False
        await ticks
        if collecting:
            gc.enable()
