"""TimescaleDB brought to the version its image has, before a release's migrations.

A newer image holds the older versions too, so a database goes on with the one it was
made with until somebody updates the extension. That can go wrong without a word: on a
newer PostgreSQL every policy of an older TimescaleDB may fail, the ones that delete and
compress old results among them.

compose.yml's own database does this as it starts, before the server can meet the older
one. Here it is done for a database that got an older one while it ran, from a backup, and
an update that failed at the start is tried again, and stops the upgrade.
"""

import asyncio
import re
from datetime import timedelta

import asyncpg

from app.core.telemetry import record_exception_in_span, spanned
from app.crud.database_role_crud import DatabaseRoleCRUD
from app.crud.timescale_update_crud import (
    InTheWay,
    TimescaleUpdateCRUD,
    TimescaleVersions,
)
from app.db.database import one_off_session, one_off_transaction
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.timescale_update")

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
    @spanned()
    async def bring_up_to_date(url: str, *, own: bool, keep: int | None = None) -> bool:
        """Update the extension of the database at `url` where it is older than its
        image's, and the database is compose.yml's `own`; whether it did. Safe beside a
        running server, whose sessions end; the caller's own, whose process id is `keep`,
        does not.

        A database of the operator's own is left as it is, and so is one whose role may
        not update it: the log says so, and the migrations go on.

        Raises:
            TimescaleUpdateRefusedError: the update failed, and undid itself.
        """
        async with one_off_session(url, as_superuser=True) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            has = await TimescaleUpdateCRUD.versions(db)
        if has is None or not is_older(has.installed, has.available):
            return False
        if not own or not has.may_update:
            logger.warning(
                "The database's TimescaleDB is older than its server's, and is its "
                "operator's to update: as a superuser, with psql -X, "
                "ALTER EXTENSION timescaledb UPDATE",
                extra={"installed": has.installed, "available": has.available},
            )
            return False
        async with one_off_session(url, as_superuser=True) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            in_the_way = await TimescaleUpdateCRUD.in_the_way(db, has)
        await TimescaleUpdateCoreService._update(url, has, in_the_way)
        async with one_off_session(url, as_superuser=True) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            ended = await TimescaleUpdateCRUD.end_other_sessions(db, keep)
        logger.info(
            "TimescaleDB is updated",
            extra={
                "installed": has.installed,
                "available": has.available,
                "sessions_ended": ended,
            },
        )
        return True

    @staticmethod
    @spanned()
    async def run_failed_policies_soon(url: str) -> None:
        """Have the policies that failed on the older version run in a few minutes. As
        the server's own role, whose they are, where there is one."""
        async with one_off_transaction(url, as_superuser=True) as db:
            await DatabaseRoleCRUD.find_only_postgres_own(db)
            policies = await TimescaleUpdateCRUD.run_failed_policies_soon(
                db, _POLICIES_RUN_WITHIN
            )
        logger.info("Failed policies run again soon", extra={"policies": policies})

    @staticmethod
    @spanned()
    async def _update(
        url: str, has: TimescaleVersions, in_the_way: list[InTheWay]
    ) -> None:
        for left in reversed(range(_TRIES)):
            try:
                await TimescaleUpdateCRUD.update(url)
            except (
                asyncpg.LockNotAvailableError,
                asyncpg.DeadlockDetectedError,
            ) as busy:
                record_exception_in_span(busy)
                if not left:
                    raise TimescaleUpdateCoreService._refused(
                        has, busy, in_the_way
                    ) from busy
                await asyncio.sleep(_BETWEEN_TRIES_SECONDS)
            except asyncpg.PostgresError as error:
                record_exception_in_span(error)
                raise TimescaleUpdateCoreService._refused(
                    has, error, in_the_way
                ) from error
            else:
                return

    @staticmethod
    def _refused(
        has: TimescaleVersions, error: asyncpg.PostgresError, in_the_way: list[InTheWay]
    ) -> TimescaleUpdateRefusedError:
        # The detail names what depends on something that the update replaces.
        said = ". ".join(part for part in (str(error.args[0]), error.detail) if part)
        named = f"{said} {error.hint or ''}"
        found = [thing.remove for thing in in_the_way if thing.named in named]
        remove = (
            "The update makes things of these names itself, and LuxSwirl makes none of "
            "them: somebody did, as its database role. Remove them as the database's "
            f"superuser (docs/guides/troubleshooting.md): {' '.join(found)} "
            if found
            else ""
        )
        return TimescaleUpdateRefusedError(
            f"TimescaleDB {has.installed} in the database could not be updated to "
            f"{has.available}, which its image has ({said}). Nothing was changed, and "
            f"what ran goes on running. {remove}Put that right, or see it fail by "
            f"hand: {UPDATE_COMMAND}. Then run this again"
        )
