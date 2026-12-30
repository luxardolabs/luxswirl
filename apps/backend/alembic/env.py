"""Alembic migration environment."""

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from alembic import context
from alembic.util import CommandError
from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
from app.db.database import one_off_connection
from app.db.migration_locks import (
    _UPGRADE_LOCK,
    PATIENCE_SECONDS,
    PAUSE_SECONDS,
    upgrade_with_short_locks,
)

# The package, not base_model: importing app.models registers every table on
# Base.metadata, which autogenerate compares against.
from app.models import Base
from app.services.core.database_role_core_service import (
    DatabaseRoleCoreService,
    DatabaseRoleRefusedError,
)
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from app.services.core.timescale_update_core_service import (
    TimescaleUpdateCoreService,
    TimescaleUpdateRefusedError,
)
from sqlalchemy import func, pool, select
from sqlalchemy.engine import Connection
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

# What a run that fails tells the operator, last of all it writes.
_WHAT_TO_DO = (
    "The database is not wholly migrated. Every migration that finished is kept. "
    "Correct what is named above, then run the same command again: it goes on from "
    "there. Until then the release before may not start on it."
)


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

    Of the settings, the server's own role comes before the database's superuser:
    what a migration makes is then the server's.
    """
    addresses = settings.database.migrates_as
    return (
        config.get_main_option("sqlalchemy.url") or addresses.app or addresses.superuser
    )


async def update_timescaledb(turn: int) -> bool:
    """Bring TimescaleDB to the version its image has: the superuser's work, and before
    anything a migration does with it. Whether it was older. `turn` is the session that
    holds this run's turn."""
    url = settings.database.migrates_as.superuser
    try:
        return await TimescaleUpdateCoreService.bring_up_to_date(
            url, own=settings.database.is_own(url), keep=turn
        )
    except TimescaleUpdateRefusedError as refused:
        raise CommandError(f"the database was not migrated: {refused}") from refused


async def prepare_role() -> None:
    """Make the server's own role, as the database's superuser, where the settings have
    both addresses (setup.sh; compose.yml, luxswirl_migrate)."""
    superuser, app = settings.database.migrates_as
    if not app or app == superuser:
        return
    try:
        await DatabaseRoleCoreService.prepare(superuser, app)
    except DatabaseRoleRefusedError as refused:
        # Which alembic prints as it is, with no traceback, and exits.
        raise CommandError(f"the database was not migrated: {refused}") from refused


async def prepare_database() -> None:
    """What only the database's superuser can do, before the migrations and in a turn of
    its own: an update ends every other session, one that migrates too. Not where a
    caller chose an address, whose database is the caller's."""
    if config.get_main_option("sqlalchemy.url"):
        return
    async with _turn(settings.database.migrates_as.superuser) as turn:
        updated = await update_timescaledb(turn)
        await prepare_role()
    if updated:
        await TimescaleUpdateCoreService.run_failed_policies_soon(get_url())


@asynccontextmanager
async def _turn(url: str) -> AsyncGenerator[int]:
    """This run's turn, by the lock that `upgrade_with_short_locks` holds through the
    revisions, and waited for as long: so no run's update ends the session of another at
    its revisions. Asked in a session of its own each time, since one that waited through
    another run's update has the version before it loaded, and gets nothing but errors.
    The process id of the session that holds it."""
    give_up_at = time.monotonic() + PATIENCE_SECONDS
    is_told = False
    while True:
        async with one_off_connection(url) as connection:
            taken, pid = (
                await connection.execute(
                    select(
                        func.pg_try_advisory_lock(_UPGRADE_LOCK), func.pg_backend_pid()
                    )
                )
            ).one()
            await connection.rollback()
            if taken:
                yield pid
                return
        if time.monotonic() >= give_up_at:
            raise CommandError(
                "the database was not migrated: another run still migrates it. Nothing "
                "was changed. Once that one has ended, run this again"
            )
        if not is_told:
            logger.warning("Another run migrates this database: waiting for its end")
            is_told = True
        await asyncio.sleep(PAUSE_SECONDS)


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
    queued behind it go, and is run again; the ones before it are done, and stay. Two
    runs at once take turns.
    """

    def run() -> None:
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

    upgrade_with_short_locks(connection, run)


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
    if not only_reads():
        await prepare_database()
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
        # that only reads (which revision is this database at?) needs no key.
        if not only_reads():
            async with AsyncSession(bind=connection) as session:
                await FieldEncryptionCoreService.require_readable_before_migrating(
                    session
                )
        await connection.commit()
        try:
            await connection.run_sync(do_run_migrations)
        except Exception as exc:
            if not only_reads():
                exc.add_note(_WHAT_TO_DO)
            raise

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
