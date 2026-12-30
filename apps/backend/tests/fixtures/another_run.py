"""Another run of the migrations, which holds its turn for as long as a test wants."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from app.db.database import one_off_connection
from app.db.migration_locks import upgrade_with_short_locks

from fixtures._db_url import WORKER_DATABASE_URL


@contextmanager
def another_run() -> Iterator[Callable[[], None]]:
    """Another run is at its revisions, until what this gives is called."""
    held, let_go = threading.Event(), threading.Event()

    def revisions() -> None:
        held.set()
        let_go.wait(30)

    async def migrates() -> None:
        async with one_off_connection(WORKER_DATABASE_URL) as connection:
            await connection.run_sync(upgrade_with_short_locks, revisions)

    other_run = threading.Thread(target=lambda: asyncio.run(migrates()))

    def ends() -> None:
        let_go.set()
        other_run.join(30)

    other_run.start()
    try:
        assert held.wait(30)
        yield ends
    finally:
        ends()
