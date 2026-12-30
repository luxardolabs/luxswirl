"""
Timescale update CRUD - TimescaleDB's own version in a database, and its update.
"""

from datetime import timedelta
from typing import NamedTuple

import asyncpg
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncSession

# A running server's statements queue behind one that waits for a lock, and end after 5.
_LOCK_TIMEOUT = "4s"


class TimescaleVersions(NamedTuple):
    """The TimescaleDB a database has, and the newest that its server could give it."""

    installed: str
    available: str
    # Whether the session may bring the one to the other.
    may_update: bool


class TimescaleUpdateCRUD:
    """Statements about the version of the extension."""

    @staticmethod
    async def versions(db: AsyncSession) -> TimescaleVersions | None:
        """None in a database without TimescaleDB."""
        row = (
            await db.execute(
                text(
                    """
                    SELECT e.extversion AS installed,
                           a.default_version::text AS available,
                           r.rolsuper AS may_update
                    FROM pg_extension e
                    JOIN pg_available_extensions a ON a.name = e.extname
                    JOIN pg_roles r ON r.rolname = current_user
                    WHERE e.extname = 'timescaledb' AND a.default_version IS NOT NULL
                    """
                )
            )
        ).one_or_none()
        return None if row is None else TimescaleVersions(*row)

    @staticmethod
    async def update(url: str) -> None:
        """Bring the extension to the version its server has, in one transaction of its
        own.

        TimescaleDB takes this as a session's first statement alone: any other loads the
        version there is. SQLAlchemy asks the server a few things as it connects, so the
        connection is the driver's own.
        """
        address = make_url(url).set(drivername="postgresql")
        connection = await asyncpg.connect(
            address.render_as_string(hide_password=False),
            server_settings={"lock_timeout": _LOCK_TIMEOUT},
        )
        try:
            await connection.execute("ALTER EXTENSION timescaledb UPDATE")
        finally:
            await connection.close()

    @staticmethod
    async def end_other_sessions(db: AsyncSession) -> int:
        """End the database's other client sessions, each of which has the version from
        before loaded and gets an error for every statement; how many. A server connects
        again by itself."""
        ended = await db.scalars(
            text(
                """
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database() AND pid <> pg_backend_pid()
                  AND backend_type = 'client backend'
                """
            )
        )
        return len(ended.all())

    @staticmethod
    async def run_failed_policies_soon(db: AsyncSession, within: timedelta) -> int:
        """Have each policy of this role's that failed when it last ran run again
        `within`; how many.
        By itself TimescaleDB waits longer after each failure, for days in the end."""
        moved = await db.scalars(
            text(
                """
                SELECT alter_job(j.job_id, next_start => now() + CAST(:within AS interval))
                FROM timescaledb_information.jobs j
                JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
                WHERE j.job_id >= 1000 AND j.scheduled
                  AND pg_has_role(j.owner::oid, 'MEMBER')
                  AND s.last_run_status = 'Failed'
                  AND s.next_start > now() + CAST(:within AS interval)
                """
            ),
            {"within": within},
        )
        return len(moved.all())
