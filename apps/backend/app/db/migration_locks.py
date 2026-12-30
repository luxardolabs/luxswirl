# luxarch:migration-locks asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit migration-locks`.
"""An alembic upgrade that waits briefly for a lock and tries again, beside a build that is serving.

The deploy migrates while the running build reads and writes. A migration that waits for a table's lock
holds up every request for that table that arrives after it, for as long as it waits (an hourly
pg_dump holds every table for its whole run); one that already holds another table's lock deadlocks with
a request that takes the two the other way round. So each wait is short, and what gives up is run again.

env.py wraps its run in it, on the connection it is handed (an async env.py's `run_sync` function
too), with one transaction for each revision, so that a retry goes on from the last revision that
committed. `run` holds these two statements and nothing else:

    def do_run_migrations(connection: Connection) -> None:
        def run() -> None:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                transaction_per_migration=True,
                compare_type=True,
                compare_server_default=True,
            )
            with context.begin_transaction():
                context.run_migrations()

        upgrade_with_short_locks(connection, run)

One upgrade at a time runs on a database: a second one waits for the first to end, then finds its work done.

What env.py does itself on the connection goes before the call, and ends with `connection.commit()`. A
caller that hands over a connection with a transaction already open owns it (a test harness that rolls
it back): the upgrade runs once in that transaction, each wait still short, with no commit and no retry,
and says so.
"""

import logging
import re
import time
from collections.abc import Callable

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

logger = logging.getLogger(__name__)

# how long one statement waits for a lock: what a request behind it waits at most
LOCK_WAIT_MS = 2_000
# how long after an attempt gave up the next one starts, so the requests it held up go first
PAUSE_SECONDS = 1.0
# how long a revision goes on losing its lock before the upgrade stops: longer than a dump that holds
# every table. Also how long an upgrade waits for another one to end
PATIENCE_SECONDS = 300.0
# lock_not_available (the wait above ran out) and deadlock_detected (Postgres ended the migration)
_LOCK_LOST = frozenset({"55P03", "40P01"})
# the advisory lock an upgrade holds, on its own connection, until it ends
_UPGRADE_LOCK = 7_305_517_120_466_309
# `+2`, `-1`, `<revision>+1`: counted from where the database stands, so a second run goes further
_RELATIVE = re.compile(r"[+-]\d+$")


def _sqlstate(error: DBAPIError) -> str:
    """The error's SQLSTATE, as asyncpg and psycopg (`sqlstate`) and psycopg2 (`pgcode`) name it."""
    found = getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)
    return str(found or "")


def _stands_at(connection: Connection) -> tuple[str, ...]:
    """The revisions the database stands at, as the run that just ended was configured to read them."""
    heads = tuple(sorted(context.get_context().get_current_heads()))
    connection.rollback()
    return heads


def _wait_for_another_upgrade(connection: Connection) -> None:
    give_up = time.monotonic() + PATIENCE_SECONDS
    said = False
    while True:
        got = connection.exec_driver_sql(
            f"SELECT pg_try_advisory_lock({_UPGRADE_LOCK})"
        )
        held = bool(got.scalar())
        connection.commit()
        if held:
            return
        if time.monotonic() >= give_up:
            raise RuntimeError("another migration of this database is still running")
        if not said:
            logger.warning("another migration of this database is running, waiting")
            said = True
        time.sleep(PAUSE_SECONDS)


def _run_until_done(connection: Connection, run: Callable[[], None]) -> None:
    lost_since = None
    stood_at = None
    while True:
        connection.exec_driver_sql(f"SET lock_timeout = {LOCK_WAIT_MS}")
        connection.commit()
        try:
            run()
            return
        except DBAPIError as error:
            connection.rollback()
            state = _sqlstate(error)
            if state not in _LOCK_LOST:
                raise
            target = str(context.get_context().opts.get("destination_rev") or "")
            if _RELATIVE.search(target):
                raise
            now, at = time.monotonic(), _stands_at(connection)
            if lost_since is None or at != stood_at:
                lost_since, stood_at = now, at
            if now - lost_since >= PATIENCE_SECONDS:
                raise
            logger.warning(
                "migration gave up waiting for a lock, trying again",
                extra={"sqlstate": state, "stands_at": ",".join(at)},
            )
        time.sleep(PAUSE_SECONDS)


def upgrade_with_short_locks(connection: Connection, run: Callable[[], None]) -> None:
    """Call `run` with each lock wait bounded, again while a lock is what stopped it. Any other error,
    a revision that goes on losing its lock for PATIENCE_SECONDS, and a lost lock on the way to a
    relative target (`-1`) are raised: the deploy stops, and the old build goes on serving."""
    if connection.dialect.name != "postgresql":
        run()
        return
    # env.py's `fileConfig(...)`, which runs after the import, turns off every logger made before it
    logger.disabled = False
    if connection.in_transaction():
        logger.warning("migration runs once, in the transaction its caller holds open")
        connection.exec_driver_sql(f"SET LOCAL lock_timeout = {LOCK_WAIT_MS}")
        run()
        return
    _wait_for_another_upgrade(connection)
    try:
        _run_until_done(connection, run)
    finally:
        if not connection.invalidated:
            connection.rollback()
            connection.exec_driver_sql("RESET lock_timeout")
            connection.exec_driver_sql(f"SELECT pg_advisory_unlock({_UPGRADE_LOCK})")
            connection.commit()
