"""TimescaleDB brought to the version its image has, before a release's migrations.

A newer image holds the older versions too, so a database goes on with the one it was
made with until somebody updates the extension. That can go wrong without a word: on a
newer PostgreSQL every policy of an older TimescaleDB may fail, and then old results are
not deleted and nothing is compressed.
"""

import asyncio
import re
from datetime import timedelta

import asyncpg
from sqlalchemy import make_url

from app.crud.database_role_crud import DatabaseRoleCRUD
from app.crud.timescale_update_crud import TimescaleUpdateCRUD, TimescaleVersions
from app.db.database import one_off_session
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.timescale_update")

# compose.yml's own database. Any other is its operator's to update.
_OWN_HOST = "timescaledb"
UPDATE_COMMAND = (
    "docker compose exec timescaledb psql -X -U luxswirl -d luxswirl "
    "-c 'ALTER EXTENSION timescaledb UPDATE'"
)
_TRIES = 30
_BETWEEN_TRIES_SECONDS = 1.0
# After the migrations, which want the same tables.
_POLICIES_RUN_WITHIN = timedelta(minutes=5)


class TimescaleUpdateRefusedError(RuntimeError):
    """TimescaleDB could not be updated, and nothing was changed. Says what to do."""


def is_older(version: str, than: str) -> bool:
    """Whether a TimescaleDB version comes before another."""

    def numbers(of: str) -> list[int]:
        return [int(number) for number in re.findall(r"\d+", of)]

    return numbers(version) < numbers(than)


class TimescaleUpdateCoreService:
    """Updates the TimescaleDB of a database."""

    @staticmethod
    async def bring_up_to_date(url: str) -> bool:
        """Update the extension where the database at `url` is compose.yml's own and has
        an older one than its image; whether it did. Safe beside a running server.

        A database of the operator's own is left as it is, and so is one whose role may
        not update it: the log says so, and the migrations go on.

        Raises:
            TimescaleUpdateRefusedError: the update failed, and undid itself.
        """
        async with one_off_session(url) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            has = await TimescaleUpdateCRUD.versions(db)
        if has is None or not is_older(has.installed, has.available):
            return False
        versions = {"installed": has.installed, "available": has.available}
        if make_url(url).host != _OWN_HOST or not has.may_update:
            logger.warning(
                "The database's TimescaleDB is older than its server's, and is its "
                "operator's to update: as a superuser, with psql -X, "
                "ALTER EXTENSION timescaledb UPDATE",
                extra=versions,
            )
            return False
        await TimescaleUpdateCoreService._update(url, has)
        async with one_off_session(url) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            ended = await TimescaleUpdateCRUD.end_other_sessions(db)
        logger.info(
            "TimescaleDB is updated",
            extra={**versions, "sessions_ended": ended},
        )
        return True

    @staticmethod
    async def run_failed_policies_soon(url: str) -> None:
        """Have the policies that failed on the older version run in a few minutes. As
        the server's own role, whose they are, and never as the superuser: that role may
        make a function of the name this calls."""
        async with one_off_session(url) as db:
            policies = await TimescaleUpdateCRUD.run_failed_policies_soon(
                db, _POLICIES_RUN_WITHIN
            )
            await db.commit()
        logger.info("Failed policies run again soon", extra={"policies": policies})

    @staticmethod
    async def _update(url: str, has: TimescaleVersions) -> None:
        for left in reversed(range(_TRIES)):
            try:
                await TimescaleUpdateCRUD.update(url)
            except (
                asyncpg.LockNotAvailableError,
                asyncpg.DeadlockDetectedError,
            ) as busy:
                if not left:
                    raise TimescaleUpdateCoreService._refused(has, busy) from busy
                await asyncio.sleep(_BETWEEN_TRIES_SECONDS)
            except asyncpg.PostgresError as error:
                raise TimescaleUpdateCoreService._refused(has, error) from error
            else:
                return

    @staticmethod
    def _refused(
        has: TimescaleVersions, error: asyncpg.PostgresError
    ) -> TimescaleUpdateRefusedError:
        return TimescaleUpdateRefusedError(
            f"TimescaleDB {has.installed} in the database could not be updated to "
            f"{has.available}, which its image has ({error.args[0]}). Nothing was "
            "changed, and what ran goes on running. Put that right, or see it fail by "
            f"hand: {UPDATE_COMMAND}. Then run this again"
        )
