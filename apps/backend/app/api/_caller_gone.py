"""Whether the caller of a request held open is still there."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Request


@asynccontextmanager
async def caller_gone(request: Request) -> AsyncIterator[asyncio.Event]:
    """An event set once the caller has closed its connection.

    Heard by a task that reads on, not by `request.is_disconnected()`: that reads under
    a cancelled scope, and a middleware between here and the server (`BaseHTTPMiddleware`)
    then loses what it read.
    """
    gone = asyncio.Event()

    async def listen() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        gone.set()

    listening = asyncio.create_task(listen())
    try:
        yield gone
    finally:
        listening.cancel()
        await asyncio.wait([listening])
