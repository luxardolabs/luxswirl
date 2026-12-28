# luxarch:test-db-left-open asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit test-db-left-open`.
"""The app engine's connections as a test ends: the pool is disposed, and one still in use is named,
closed and fails that test.

SQLAlchemy's `dispose()` closes only the connections that are checked in. One a leftover task,
thread or unclosed session still holds is skipped without a word, and Python reports it when the
garbage collector meets it, inside whichever test is running then. So each test's checkouts from the
app's engine are watched, and what is still out as it ends is closed there.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from sqlalchemy import event

from .identity import _LUXARCH_TEST_DB_REFUSED, _luxarch_test_db_in_test

_ANOTHER_LOOP = (
    "a connection opened on another event loop (a sync TestClient) could not be closed from the "
    "test's: drive an async app with httpx.AsyncClient"
)


def watch(engine: object) -> Callable[[], str]:
    """Watch `engine`'s pool. The call returned stops watching, closes every connection still out
    and says what it closed ("" when none was out)."""
    pool_of = getattr(engine, "sync_engine", engine)
    out: dict[int, Any] = {}

    def checkout(dbapi_conn: object, record: object, proxy: Any) -> None:
        out[id(record)] = proxy

    def back(dbapi_conn: object, record: object) -> None:
        out.pop(id(record), None)

    listeners = (("checkout", checkout), ("checkin", back), ("detach", back))
    for name, fn in listeners:
        event.listen(pool_of, name, fn)

    def close() -> str:
        for name, fn in listeners:
            event.remove(pool_of, name, fn)
        held = list(out.values())
        out.clear()
        if not held:
            return ""
        what = (
            f"the test ended with {len(held)} connection(s) of the app's engine still in use: "
            "close every session and connection it opens (`async with`), and await or cancel "
            "every task and thread it starts before it ends"
        )
        running = _tasks()
        for proxy in held:
            # the driver connection is ended with no round trip, and the pool forgets it
            proxy.invalidate()
        return what + (f". Tasks still running: {running}" if running else "")

    return close


def _tasks() -> str:
    """The unfinished tasks of the running loop beside the current one, by their coroutine."""
    try:
        here = asyncio.current_task()
        others = [t for t in asyncio.all_tasks() if t is not here]
    except RuntimeError:  # a sync suite: no loop is running
        return ""
    names = (getattr(t.get_coro(), "__qualname__", t.get_name()) for t in others)
    return ", ".join(sorted(names))


async def dispose(engine: Any) -> None:
    """Dispose the async engine's pool from the test's loop. A connection of another loop cannot be
    closed from it: dropped, and recorded as a refusal of this test."""
    try:
        await engine.dispose()
    except Exception:
        await engine.dispose(close=False)
        _LUXARCH_TEST_DB_REFUSED.append(_luxarch_test_db_in_test(_ANOTHER_LOOP))
