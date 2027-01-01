"""The reports that read the results of days: a few at once, however many are asked for.

One takes a connection to the database for as long as half a minute where many checks
report, and every role may ask for one. Without a bound, one user who asks again and again
would hold every connection the server has, and nobody else's request would be answered.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from functools import update_wrapper
from typing import Any, Concatenate

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ReportsBusyException

# How many are read at once in a server process, of its pool's 20 connections and more.
AT_ONCE = 4
# How long one waits for its turn: with its own reading after it, it ends within the
# minute a front gives a request.
WAIT_SECONDS = 10.0


class Turns:
    """At most `at_once` readings; one that gets no turn in `wait` seconds is refused."""

    def __init__(self, at_once: int = AT_ONCE, wait: float = WAIT_SECONDS) -> None:
        self._free = asyncio.Semaphore(at_once)
        self._wait = wait

    @asynccontextmanager
    async def one(self, *, may_wait: bool) -> AsyncIterator[None]:
        """A turn.

        Raises:
            ReportsBusyException: None came free in time, or at once where it may not wait
        """
        if self._free.locked() and not may_wait:
            raise ReportsBusyException()
        try:
            await asyncio.wait_for(self._free.acquire(), self._wait)
        except TimeoutError:
            raise ReportsBusyException() from None
        try:
            yield
        finally:
            self._free.release()


turns = Turns()


def takes_a_turn[**P, T](
    read: Callable[Concatenate[AsyncSession, P], Awaitable[T]],
) -> Callable[Concatenate[AsyncSession, P], Coroutine[Any, Any, T]]:
    """`read`, which is given the session first, in its turn. A request waits for one only
    while its session holds no connection: one that has used it already is refused at once,
    since as it waited it would hold what the bound is there to spare."""

    async def in_turn(db: AsyncSession, /, *args: P.args, **kwargs: P.kwargs) -> T:
        async with turns.one(may_wait=not db.in_transaction()):
            return await read(db, *args, **kwargs)

    update_wrapper(in_turn, read)
    return in_turn
