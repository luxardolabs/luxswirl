"""Alembic migration environment."""

import asyncio
import logging
import re
import time

from alembic import context
from alembic.migration import MigrationContext
from alembic.util import CommandError
from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options

# The package, not base_model: importing app.models registers every table on
# Base.metadata, which autogenerate compares against.
from app.models import Base
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from sqlalchemy import func, pool, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_engine_from_config
from sqlalchemy.sql.schema import SchemaItem

config = context.config

# The server's own logging setup, never fileConfig(): when the app or the test
# harness migrates in-process, env.py runs inside the server, and fileConfig
# disables every logger alembic.ini does not name (the whole `luxswirl.*`
# namespace). The same options as app/main.py, so whichever runs last installs
# the same thing; as its own process (the container CMD) it gets JSON lines too.
configure_logging(**logging_options())

# Target metadata for autogenerate support.
target_metadata = Base.metadata

logger = logging.getLogger(__name__)

# How long a statement of a migration waits for a lock. The server of the release
# before answers while the deploy migrates, and every request that needs the table
# queues behind the wait. It is shorter than PostgreSQL's deadlock_timeout (1 s), so in
# a crossing it is the migration that gives way, before a request is ended for it.
_LOCK_WAIT_MS = 500
# An autovacuum in the way gives way only to a wait that outlasts deadlock_timeout. So
# while a vacuum is at work, every other try waits that long and a little more. (To set
# deadlock_timeout itself is a superuser's.) Never as long as a request may wait.
_PAST_DEADLOCK_TIMEOUT_MS = 500
_LONGEST_WAIT_MS = 3000
# How long after the first lock it did not get a revision is still tried again, and the
# pause before each try, in which the requests that queued go on. One whose tries are
# long gets so many whatever the time, and so one that waits for a vacuum to give way.
_KEEP_TRYING_SECONDS = 300.0
_FEWEST_TRIES = 3
_PAUSE_SECONDS = 0.5
# The advisory lock a run holds to its end: two at once take turns. And how often the
# second asks: a statement that waited for it would hold up an index built concurrently.
_ONE_RUN_LOCK = (1_826_301_600, 0)
_TURN_SECONDS = 1.0
# What a run that fails tells the operator, last of all it writes.
_WHAT_TO_DO = (
    "The database is not wholly migrated. Every migration that finished is kept. "
    "Correct what is named above, then run the same command again: it goes on from "
    "there. Until then the release before may not start on it."
)
# PostgreSQL's lock_not_available and deadlock_detected.
_NO_LOCK = frozenset({"55P03", "40P01"})


def include_object(
    object: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """Exclude TimescaleDB-managed objects from autogenerate / `alembic check`.

    `create_hypertable()` (run at app boot, not in migrations) auto-creates a
    time index named ``<table>_<timecol>_idx`` on each hypertable. It isn't in
    the models, so without this filter every booted DB (dev AND production) would
    report a spurious "remove_index" — and alembic must never try to drop an
    index TimescaleDB owns. Model-declared indexes use idx_/ix_/uq_ prefixes, so
    a reflected `*_idx` index without one of those is TimescaleDB's.
    """
    timescale_owned = (
        type_ == "index"
        and reflected
        and compare_to is None
        and name is not None
        and name.endswith("_idx")
        and not name.startswith(("idx_", "ix_", "uq_"))
    )
    return not timescale_owned


def get_url() -> str:
    """The CALLER's url wins; settings are only the fallback.

    env.py runs *after* a caller sets `sqlalchemy.url` on the Config, so an
    env.py that picks its own url silently overrides it — and the test harness
    hands alembic the throwaway database it has just created. Getting this
    backwards means `make test` migrates whatever env.py chose (under the dev
    env file: the dev database) while the harness's own dev-DB guard reports
    fine, because it validates the url the fixture *intends* and the override
    happens two layers down inside alembic.

    `alembic.ini` deliberately carries no `sqlalchemy.url` — with a value there
    the two are indistinguishable through the Config and no expression can
    prefer the caller — so a bare `alembic upgrade head` still falls through to
    settings. Enforced by repo.alembic_env_honors_caller_url.
    """
    return config.get_main_option("sqlalchemy.url") or settings.database.url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode — emits SQL without connecting."""
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transaction_per_migration=True,
        include_object=include_object,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations using the given sync connection, beside a server that answers.

    A revision that does not get a lock in time is undone, lets the requests that
    queued behind it go, and is run again; the ones before it are done, and stay. Each
    revision has its own time to be tried in.
    """
    _take_turn(connection)
    wait_ms = _LOCK_WAIT_MS
    behind: tuple[str, ...] | None = None
    tries = 0
    give_up_at = 0.0
    while True:
        connection.execute(text(f"SET lock_timeout = {wait_ms}"))
        connection.commit()
        try:
            _run_migrations_once(connection)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in _NO_LOCK:
                exc.add_note(_WHAT_TO_DO)
                raise
            connection.rollback()
            done = MigrationContext.configure(connection).get_current_heads()
            now = time.monotonic()
            if done != behind:
                # The first miss of this revision: the ones before it are done.
                behind, tries, give_up_at = done, 0, now + _KEEP_TRYING_SECONDS
            tries += 1
            if now >= give_up_at and tries >= _FEWEST_TRIES:
                exc.add_note(_WHAT_TO_DO)
                raise
            is_long_next = wait_ms == _LOCK_WAIT_MS and _vacuum_at_work(connection)
            wait_ms = _long_wait_ms(connection) if is_long_next else _LOCK_WAIT_MS
            connection.rollback()
            logger.warning("A table is in use: the migration is tried again")
            time.sleep(_PAUSE_SECONDS)
        except Exception as exc:
            exc.add_note(_WHAT_TO_DO)
            raise
        else:
            return


def _take_turn(connection: Connection) -> None:
    """Wait until no other run migrates this database; the lock ends with the
    connection. The second run then finds what the first did done."""
    is_told = False
    while True:
        taken = connection.scalar(select(func.pg_try_advisory_lock(*_ONE_RUN_LOCK)))
        connection.commit()
        if taken:
            return
        if not is_told:
            logger.warning("Another run migrates this database: waiting for its end")
            is_told = True
        time.sleep(_TURN_SECONDS)


def _vacuum_at_work(connection: Connection) -> bool:
    """Whether another session holds a table as a vacuum does, and no request: told
    from its lock, which every role may read, as it may not read who holds it."""
    return bool(
        connection.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'relation'"
                " AND mode = 'ShareUpdateExclusiveLock' AND granted"
                " AND pid <> pg_backend_pid() AND database ="
                " (SELECT oid FROM pg_database WHERE datname = current_database()))"
            )
        )
    )


def _long_wait_ms(connection: Connection) -> int:
    """A wait for a lock that an autovacuum in the way gives way to."""
    deadlock_timeout_ms = connection.scalar(
        text("SELECT setting::int FROM pg_settings WHERE name = 'deadlock_timeout'")
    )
    return min(
        int(deadlock_timeout_ms or 0) + _PAST_DEADLOCK_TIMEOUT_MS, _LONGEST_WAIT_MS
    )


def _run_migrations_once(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # A lock is held to the end of its transaction. Kept into the next revision,
        # on another table, it crosses with a request that takes the two the other
        # way round, so each revision is a transaction of its own.
        transaction_per_migration=True,
        include_object=include_object,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


# The commands that read the database and write nothing, by the function each runs.
_READS = frozenset({"check", "current", "history"})


def only_reads() -> bool:
    """Whether the command typed is known to write nothing. Alembic run by code names
    no command, so it is taken for one that writes."""
    command = getattr(config.cmd_opts, "cmd", None)
    return command is not None and command[0].__name__ in _READS


def _refuse_several_steps() -> None:
    """A run counts such steps from where the database is, and one that missed a lock
    after the first is run again from there: it would go too far."""
    asked = str(getattr(config.cmd_opts, "revision", ""))
    if re.fullmatch(r"[+-]\d+", asked) and abs(int(asked)) > 1:
        raise CommandError(
            f"{asked} counts from where the database is, which is not safe to run again "
            "after a lock it did not get. Name the revision to end at, or go one step "
            "at a time"
        )


async def run_async_migrations() -> None:
    """Build a fresh async engine and run migrations against it."""
    _refuse_several_steps()
    configuration = config.get_section(config.config_ini_section) or {}
    # get_url() consults the Config first, so this assignment re-states the
    # caller's own value rather than overriding it.
    configuration["sqlalchemy.url"] = get_url()

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        # A failed migration statement's error carries no bound values (a
        # migration rewrites secrets: check configs, job params).
        hide_parameters=True,
    )

    async with connectable.connect() as connection:
        # A revision that rewrites an encrypted column writes under the key
        # configured now, so a key that cannot read what is stored stops the
        # upgrade here, before any revision runs, as it stops the server. A command
        # that only reads (which revision is this database at?) needs no key, and
        # waits for no run that migrates.
        if not only_reads():
            async with AsyncSession(bind=connection) as session:
                await FieldEncryptionCoreService.require_readable_before_migrating(
                    session
                )
            await connection.rollback()
            await connection.run_sync(do_run_migrations)
        else:
            await connection.run_sync(_run_migrations_once)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Online migrations always run via a fresh async engine."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    logger.info("Running migrations in offline mode")
    run_migrations_offline()
else:
    logger.info("Running migrations in online mode")
    run_migrations_online()
