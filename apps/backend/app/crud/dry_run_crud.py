"""
Dry run CRUD - a run whose every write is undone, beside the writes that are not.
"""

import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CheckBusyException, ValidationException
from app.crud._request_wait import every_wait_bounded, lost_a_lock, waited_out

# How long a run that will be undone may take, for a request a proxy gives about a
# minute, and how often it looks whether it is in a write's way.
UNDONE_SECONDS = 45
LOOK_EVERY = 0.5
_UNDONE = "undone_run"
# Another transaction waits for a row this one holds. A wait for an advisory lock is of
# a write that judges many checks, which waits its turn or is told that it is busy.
# From pg_locks, read as it is now: a transaction is shown pg_stat_activity's sessions
# as they were when it first asked.
_A_ROW_IS_WAITED_FOR = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
    "AND locktype IN ('transactionid', 'tuple') "
    "AND pg_backend_pid() = ANY (pg_blocking_pids(pid)))"
)


@dataclass
class _Undone:
    """When a run that will be undone must end, and when it looks again."""

    ends: float
    looks: float


class DryRunCRUD:
    """What a dry run does to the transaction it is in."""

    @staticmethod
    @asynccontextmanager
    async def undone(db: AsyncSession) -> AsyncGenerator[None]:
        """A savepoint that is always rolled back: what is written inside it is gone at
        its end, and every row and advisory lock taken inside it is given back. A
        request waits for each lock inside it at most part of its statement timeout,
        and a run over many checks gives way (`give_way`).

        Raises:
            CheckBusyException: Another write holds what it needs; it ran no further.
        """
        savepoint = await db.begin_nested()
        now = time.monotonic()
        db.info[_UNDONE] = _Undone(ends=now + UNDONE_SECONDS, looks=now + LOOK_EVERY)
        try:
            async with every_wait_bounded(db):
                yield
        except SQLAlchemyError as e:
            if lost_a_lock(e):
                raise CheckBusyException() from e
            raise
        finally:
            del db.info[_UNDONE]
            await savepoint.rollback()

    @staticmethod
    async def give_way(db: AsyncSession) -> None:
        """Between two checks of a run that will be undone (`undone`; nothing in any
        other): end it when a write waits for a row it holds, since what it does is for
        nobody but its caller, or when it took as long as a request may.

        Raises:
            CheckBusyException: A write waits: an operator's pause or revoke, say.
            ValidationException: It ran too long.
        """
        run: _Undone | None = db.info.get(_UNDONE)
        now = time.monotonic()
        if run is None or now < run.looks:
            return
        if now > run.ends:
            raise ValidationException(
                f"This dry run took over {UNDONE_SECONDS} seconds, and was ended. Send "
                "it in parts, or without dry_run"
            )
        run.looks = now + LOOK_EVERY
        if await db.scalar(_A_ROW_IS_WAITED_FOR):
            raise CheckBusyException()

    @staticmethod
    def end_if_busy(db: AsyncSession, error: Exception) -> None:
        """End a run over many checks that keeps each one's failure, when `error` is a
        wait for a lock that ran out or, in one that will be undone, a deadlock it was
        ended to break: of the checks, it says nothing.

        Raises:
            CheckBusyException: It is.
        """
        lost = lost_a_lock if _UNDONE in db.info else waited_out
        if lost(error):
            raise CheckBusyException() from error
