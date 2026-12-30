"""The app's sessions on few connections, so a test can say who holds them."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from app.db.database import AsyncSessionLocal, engine
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import QueuePool


@asynccontextmanager
async def pool_of(size: int) -> AsyncIterator[Callable[[], int]]:
    """The app's sessions on a pool that holds `size` connections and no more. Yields
    what counts those in use."""
    small = create_async_engine(
        engine.url,
        pool_size=size,
        max_overflow=0,
        pool_timeout=20,
        # The app's own, which bounds a request's wait for a lock.
        connect_args={"server_settings": {"statement_timeout": "5000"}},
    )
    pool = small.pool
    assert isinstance(pool, QueuePool)
    usual = AsyncSessionLocal.kw["bind"]
    AsyncSessionLocal.configure(bind=small)
    try:
        yield pool.checkedout
    finally:
        AsyncSessionLocal.configure(bind=usual)
        await small.dispose()
