"""Rendered HTML kept for a few seconds, for a page anyone may ask for.

What one render costs is then spent once per key and period, however many ask:
requests that arrive while a key is being drawn wait for that one render. The key
must name everything the HTML depends on that may not be a few seconds late (a
page's id and version among them): an entry is dropped only by age or for room.
"""

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Hashable


class RenderCache:
    """At most `max_entries` renders and `max_bytes` of HTML, each for `ttl`
    seconds. The oldest go first; the newest is kept even when it is larger than
    `max_bytes` alone, since the largest page is the one that costs most."""

    def __init__(
        self,
        *,
        ttl: float,
        max_entries: int,
        max_bytes: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._clock = clock
        # Oldest first: (when drawn, the HTML).
        self._kept: dict[Hashable, tuple[float, str]] = {}
        self._drawing: dict[Hashable, asyncio.Future[str]] = {}

    async def get(
        self,
        key: Hashable,
        draw: Callable[[], Awaitable[str]],
        *,
        wait: float | None = None,
    ) -> str:
        """The HTML kept for `key`, or `draw`'s, kept from now. A failed draw
        fails every request waiting for it; one cut off leaves it to the next.

        Raises:
            TimeoutError: Another request's draw went on for `wait` seconds
        """
        while (html := self._fresh(key)) is None:
            drawing = self._drawing.get(key)
            if drawing is None:
                return await self._draw(key, draw)
            done, _ = await asyncio.wait({drawing}, timeout=wait)
            if not done:
                raise TimeoutError("Another request still draws it")
            if not drawing.cancelled():
                return drawing.result()
        return html

    def clear(self) -> None:
        """Forget every render."""
        self._kept.clear()

    def _fresh(self, key: Hashable) -> str | None:
        drawn_at, html = self._kept.get(key, (None, None))
        if drawn_at is None or self._clock() - drawn_at >= self._ttl:
            return None
        return html

    async def _draw(self, key: Hashable, draw: Callable[[], Awaitable[str]]) -> str:
        drawing = asyncio.get_running_loop().create_future()
        self._drawing[key] = drawing
        try:
            html = await draw()
            self._keep(key, html)
            drawing.set_result(html)
            return html
        except Exception as exc:
            drawing.set_exception(exc)
            # Read here, so that one nobody waits for is not reported as lost.
            drawing.exception()
            raise
        finally:
            del self._drawing[key]
            drawing.cancel()

    def _keep(self, key: Hashable, html: str) -> None:
        now = self._clock()
        self._kept.pop(key, None)
        self._kept[key] = (now, html)
        held = sum(sys.getsizeof(kept) for _, kept in self._kept.values())
        for old, (drawn_at, kept) in list(self._kept.items())[:-1]:
            if (
                now - drawn_at < self._ttl
                and len(self._kept) <= self._max_entries
                and held <= self._max_bytes
            ):
                break
            del self._kept[old]
            held -= sys.getsizeof(kept)
