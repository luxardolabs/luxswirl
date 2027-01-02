"""LuxSwirl's tables of results made TimescaleDB's, with the rows they hold.

The server's start converts the empty tables of a new database (`init_timescale`). A
table that took rows before (a first start that met a lock, a database that got the
extension late) is converted here, by `alembic upgrade` once the revisions are done:
that takes a minute for a million results or so, and nobody can read or write the table
meanwhile, which a server that starts has no time for.

Each table is one transaction, so a conversion that is cut off leaves it as it was.
"""

import asyncio
import itertools
import time
from collections.abc import Callable

from sqlalchemy.exc import DBAPIError

from app.core.telemetry import record_exception_in_span, spanned
from app.crud.hypertable_crud import HypertableCRUD, TimeTable
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import one_off_session, one_off_transaction
from app.db.migration_locks import PATIENCE_SECONDS

# A lock not free in time, and a deadlock with the server that still runs.
_TRY_AGAIN = frozenset({"55P03", "40P01"})
_BETWEEN_TRIES_SECONDS = 1.0
# Less than PostgreSQL's deadlock_timeout (1 s), so that in a crossing this gives way and
# no request does; and every third time longer, since an autovacuum gives way to nothing
# shorter.
_LOCK_WAIT, _PAST_DEADLOCK_TIMEOUT = "500ms", "1500ms"
# Once the tables are held, for a lock inside TimescaleDB: to give up there would throw
# away minutes of work.
_LOCK_WAIT_AT_WORK = "30s"


class NotConvertedError(RuntimeError):
    """A table that holds rows could not be converted, and is as it was. Says why."""


class HypertableCoreService:
    """Converts the tables that hold rows."""

    @staticmethod
    @spanned()
    async def to_convert(url: str) -> list[TimeTable]:
        """The tables of the database at `url` that TimescaleDB has yet to take, those
        that are empty among them. None in a database without the extension."""
        async with one_off_session(url) as db:
            if not await TimescaleCRUD.has_timescaledb(db):
                return []
            return await HypertableCRUD.not_converted(db)

    @staticmethod
    @spanned()
    async def convert(url: str, tell: Callable[[str], None]) -> int:
        """Convert each table that holds rows, as the role of `url`; how many. `tell` is
        given a line before and after each. One that is empty is left to the server.

        Raises:
            NotConvertedError: a table stayed in use, or the database refused it. Those
                before it are converted, and stay so.
        """
        converted = 0
        for of in await HypertableCoreService.to_convert(url):
            converted += await HypertableCoreService._convert(url, of, tell)
        return converted

    @staticmethod
    @spanned()
    async def needs_a_start(url: str) -> bool:
        """Whether results are converted and lack the figures that the pages read, which
        the server makes as it starts."""
        async with one_off_session(url) as db:
            return await TimescaleCRUD.has_timescaledb(
                db
            ) and await HypertableCRUD.results_without_hourly(db)

    @staticmethod
    @spanned()
    async def _convert(url: str, of: TimeTable, tell: Callable[[str], None]) -> bool:
        give_up_at = time.monotonic() + PATIENCE_SECONDS
        for tried in itertools.count(1):
            try:
                return await HypertableCoreService._try(
                    url, of, _LOCK_WAIT if tried % 3 else _PAST_DEADLOCK_TIMEOUT, tell
                )
            except DBAPIError as error:
                record_exception_in_span(error)
                if getattr(error.orig, "sqlstate", None) not in _TRY_AGAIN:
                    raise NotConvertedError(
                        f"{of.name} could not be converted for TimescaleDB, and is as it "
                        f"was: {str(error.orig).splitlines()[0]}"
                    ) from error
                if time.monotonic() >= give_up_at:
                    raise NotConvertedError(
                        f"{of.name} stayed in use for {PATIENCE_SECONDS / 60:.0f} "
                        "minutes, so it was not converted for TimescaleDB, and is as it "
                        "was"
                    ) from error
            await asyncio.sleep(_BETWEEN_TRIES_SECONDS)
        raise NotConvertedError(f"{of.name} was not converted")

    @staticmethod
    @spanned()
    async def _try(
        url: str, of: TimeTable, lock_wait: str, tell: Callable[[str], None]
    ) -> bool:
        async with one_off_transaction(url) as db:
            await HypertableCRUD.set_limits(db, lock_wait)
            if not await HypertableCRUD.has_rows(db, of):
                return False
            await HypertableCRUD.hold_for_conversion(db, of)
            tell(
                f"Converting {of.name} for TimescaleDB, with the rows it holds "
                f"({await HypertableCRUD.size(db, of)}). Results wait until it is done: "
                "a minute for a million of them, or longer"
            )
            began = time.monotonic()
            await HypertableCRUD.set_limits(db, _LOCK_WAIT_AT_WORK)
            await HypertableCRUD.convert_with_rows(db, of)
        tell(f"Converted {of.name} in {time.monotonic() - began:.0f} s")
        return True
