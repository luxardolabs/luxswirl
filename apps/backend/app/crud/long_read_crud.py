"""Reads that may take long, held to a time of their own."""

from collections.abc import Awaitable, Callable

from sqlalchemy import Integer, String, cast, func, select
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

# The share of the transaction's statement timeout one such read may take (the web
# pool's 5 s gives 3 s), so that another can follow one that was cut off.
_SHARE = 0.6
_AS_A_LONG_READ = select(
    # A plan made for any period opens every day of results there is, and the database
    # may turn to one after a statement has run five times on a connection.
    func.set_config("plan_cache_mode", "force_custom_plan", True),
    # 0, none, where the transaction has none.
    func.set_config(
        "statement_timeout",
        cast(
            cast(
                func.extract(
                    "epoch", cast(func.current_setting("statement_timeout"), INTERVAL)
                )
                * 1000
                * _SHARE,
                Integer,
            ),
            String,
        ),
        True,
    ),
)
# PostgreSQL query_canceled: what a statement past its timeout ends with.
_QUERY_CANCELED = "57014"


class LongReadCRUD:
    """Holds a read to a time of its own."""

    @staticmethod
    async def unless_cut_off[T](
        db: AsyncSession, read: Callable[[], Awaitable[T]]
    ) -> T | None:
        """What `read` gives, which writes nothing; None when a statement of it was cut
        off, the transaction then as it was before.

        Its savepoint is always rolled back, with whatever it set; it is on the
        connection, so nothing pending is flushed ahead of it."""
        connection = await db.connection()
        try:
            async with connection.begin_nested() as reading:
                found = await read()
                await reading.rollback()
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != _QUERY_CANCELED:
                raise
            return None
        return found

    @staticmethod
    async def in_its_time[T](
        db: AsyncSession, read: Callable[[], Awaitable[T]]
    ) -> T | None:
        """What `read` gives, which only reads and gives rows, never objects of the session;
        None when it was cut off, the transaction then as it was before, both settings
        among it."""

        async def held() -> T:
            await db.execute(_AS_A_LONG_READ)
            return await read()

        return await LongReadCRUD.unless_cut_off(db, held)
