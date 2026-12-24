"""How many checks run at once: one limiter, whose size can change while it is used.

A new limiter for a new size would leave every run already waiting on the old one, in
its old order and at its old size, however far the limit was raised.
"""

import asyncio
from collections import deque


class CheckSlots:
    """The slots checks run in, given to those that wait in the order they came.

    A lower limit takes no slot back: those in use are given out again only once
    fewer than the new limit are held. A higher one starts waiting runs at once.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._held = 0
        self._waiting: deque[asyncio.Future[None]] = deque()

    @property
    def limit(self) -> int:
        """The most slots held at once."""
        return self._limit

    @limit.setter
    def limit(self, most: int) -> None:
        self._limit = most
        self._hand_out()

    def locked(self) -> bool:
        """Whether a run that asks now has to wait."""
        return self._held >= self._limit or bool(self._waiting)

    async def acquire(self) -> None:
        """Take a slot, waiting for one behind those that came before."""
        if not self.locked():
            self._held += 1
            return
        turn = asyncio.get_running_loop().create_future()
        self._waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if turn.cancelled():
                if turn in self._waiting:
                    self._waiting.remove(turn)
            else:
                # The slot was handed over as the wait was cancelled.
                self.release()
            raise

    def release(self) -> None:
        """Give a slot back."""
        self._held -= 1
        self._hand_out()

    def _hand_out(self) -> None:
        while self._waiting and self._held < self._limit:
            turn = self._waiting.popleft()
            if not turn.done():
                self._held += 1
                turn.set_result(None)

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *_: object) -> None:
        self.release()
