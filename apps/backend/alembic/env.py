"""Alembic migration environment."""

import asyncio
import logging
import re
import time
import traceback
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, suppress

from alembic import context
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError, messaging
from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
from app.db.database import (
    OWN_LOCK_WAIT,
    one_off_connection,
    one_off_session,
    tls_arguments,
)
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
from app.services.core.field_encryption_core_service import (
    FieldEncryptionCoreService,
    KeyNotJudgedError,
)
from app.services.core.hypertable_core_service import (
    HypertableCoreService,
    NotConvertedError,
)
from app.services.core.schema_revision_core_service import (
    PostgresNotMovedError,
    SchemaRevisionCoreService,
)
from app.services.core.timescale_update_core_service import (
    TimescaleUpdateCoreService,
    TimescaleUpdateRefusedError,
)
from sqlalchemy import event, func, pool, select
from sqlalchemy.engine import Connection, Engine, ExceptionContext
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

# What a run that fails tells the operator, last of all it writes: an upgrade and a
# downgrade that ended part of the way, and either that never got anywhere.
_UPGRADE_CUT_OFF = (
    "The database is not wholly migrated. Every migration that finished is kept. "
    "Correct what is named above, then run the same command again: it goes on from "
    "there. Until then the release before may not start on it."
)
_DOWNGRADE_CUT_OFF = (
    "Every step back that finished is kept. Correct what is named above, then run the "
    "same command again: it goes on from there."
)
_NO_MIGRATION_DONE = (
    "No migration was done: the database is at the revision it was at. Correct what is "
    "named above (a lock timeout is a table that was in use, and passes), then run the "
    "same command again."
)
_AHEAD = (
    "No migration was done: a newer release migrated this database, and this release has "
    "no migration to run on it. The server may start on it as it is."
)
_NOT_KNOWN = (
    "Whether the last migration was done cannot be told: the database did not answer as "
    "it was to be kept. Correct what is named above. `alembic upgrade head`, run again, "
    "does what is left; before a step counted from where the database is, see where "
    "that is with `alembic current`."
)
# The exit statuses of a typed command that failed, which setup.sh knows it by. It takes
# any but the first two for one of a run that leaves open what it did, as one is that
# ended before it could say, or with a setting refused as this file is read.
_EXIT_NO_MIGRATION_DONE = 3
_EXIT_CUT_OFF = 4
_EXIT_NOT_KNOWN = 5
# An upgrade of a database that a newer release migrated, with all before the migrations
# done: backup.sh goes on from it.
_EXIT_AHEAD = 6

_WAITS = "Another run migrates this database: waiting for its end"
# Of a run that waited in vain, before its migrations and after them.
_NOT_MIGRATED = (
    "the database was not migrated: another run still migrates it. Nothing was changed"
)
_NOT_CONVERTED = (
    "the tables of results were not converted for TimescaleDB: another run still "
    "migrates the database"
)
# What setup.sh starts the server again for (tell_of_a_wait, needs_a_start there).
_START = (
    "The server makes the figures of the converted tables as it starts: restart one that "
    "runs"
)
# PostgreSQL's words for a password it refuses, and for a role that may not sign in.
_NOBODY_THERE = frozenset({"28P01", "28000"})


# Statements that change nothing to be kept. A SELECT is taken for one, whatever the
# functions it calls do.
_KEEPS_NOTHING = re.compile(r"\s*(SELECT|SHOW|SET|RESET)\b", re.IGNORECASE)


class _Progress:
    """Whether a migration of this run, or a part of one, is in the database to stay.

    SQLAlchemy tells of a commit before it is made, and of one that failed. So one has
    returned once the connection goes on to what comes after it.
    """

    migrated = False
    # The database did not say whether it kept a migration, or a part of one.
    in_doubt = False
    # An upgrade found the database at a newer release's revision.
    ahead = False

    # Of the open transaction: a migration's last, and one that changed something.
    _finishes = False
    _changed = False
    # In a migration's `autocommit_block()`, where each statement is kept as it ends.
    _keeps_each = False

    def follow(self, engine: Engine) -> None:
        event.listen(engine, "begin", self._begins)
        event.listen(engine, "rollback", self._undone)
        event.listen(engine, "set_connection_execution_options", self._set_to)
        event.listen(engine, "after_cursor_execute", self._executed)
        event.listen(engine, "handle_error", self._failed)

    def finished(
        self, ctx: object, step: object, heads: object, run_args: object
    ) -> None:
        """Alembic's word that a migration is done, just before its commit."""
        self._finishes = True

    def _begins(self, _: Connection) -> None:
        """The commit before this has returned."""
        self.migrated |= self._finishes
        self._finishes = self._changed = False

    def _undone(self, _: Connection) -> None:
        self._finishes = self._changed = False

    def _set_to(self, _: Connection, options: Mapping[str, object]) -> None:
        """A migration enters its `autocommit_block()`, which has committed what the
        migration did before it, or leaves it."""
        if "isolation_level" not in options:
            return
        self._keeps_each = options["isolation_level"] == "AUTOCOMMIT"
        if self._keeps_each:
            self.migrated |= self._changed
            self._changed = False

    def _executed(
        self,
        _: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if _KEEPS_NOTHING.match(statement):
            return
        if self._keeps_each:
            self.migrated = True
        else:
            self._changed = True

    def _failed(self, error: ExceptionContext) -> None:
        """An error of a commit, which has no statement, or of a statement. PostgreSQL's
        own ERROR undid it. After anything else, a lost connection or the server's end,
        it may have been kept."""
        if error.statement is None:
            to_be_kept = self._finishes or self._changed
            self._finishes = self._changed = False
        else:
            to_be_kept = self._keeps_each and not _KEEPS_NOTHING.match(error.statement)
        said = getattr(error.original_exception.__cause__, "severity_en", None)
        if to_be_kept and said != "ERROR":
            self.in_doubt = True


_progress = _Progress()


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


async def require_postgres(url: str) -> None:
    """Refuse compose.yml's own database while it is on the PostgreSQL before this
    release's: a deploy that went on would stop it, and start none in its place."""
    async with one_off_session(url, as_superuser=True) as session:
        try:
            await SchemaRevisionCoreService.require_postgres(
                session, settings.database.expected_postgres_major
            )
        except PostgresNotMovedError as refused:
            raise CommandError(f"the database was not migrated: {refused}") from refused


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
    superuser = settings.database.migrates_as.superuser
    async with _turn(superuser) as turn:
        await require_postgres(superuser)
        # A key that is not this database's stops the run before it writes anything.
        try:
            await FieldEncryptionCoreService.require_readable_before_preparing(
                superuser
            )
        except KeyNotJudgedError as unread:
            raise CommandError(f"the database was not migrated: {unread}") from unread
        updated = await update_timescaledb(turn)
        await prepare_role()
    if updated:
        await TimescaleUpdateCoreService.run_failed_policies_soon(get_url())


@asynccontextmanager
async def _turn(url: str, in_vain: str = _NOT_MIGRATED) -> AsyncGenerator[int]:
    """This run's turn, by the lock that `upgrade_with_short_locks` holds through the
    revisions, and waited for as long: so no run's update ends the session of another at
    its revisions. Asked in a session of its own each time, since one that waited through
    another run's update has the version before it loaded, and gets nothing but errors.
    The process id of the session that holds it. `in_vain` is what the error says of a
    run that got none."""
    give_up_at = time.monotonic() + PATIENCE_SECONDS
    is_told = False
    while True:
        async with one_off_connection(url, as_superuser=True) as connection:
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
            raise CommandError(f"{in_vain}. Once that one has ended, run this again")
        if not is_told:
            # Not logged: setup.sh shows it, at whatever level the server logs.
            messaging.msg(_WAITS, flush=True)
            is_told = True
        await asyncio.sleep(PAUSE_SECONDS)


def _is_at_head(connection: Connection) -> bool:
    """Whether the run left the database at the newest revision, whose tables are the
    ones the server converts."""
    stands_at = MigrationContext.configure(connection).get_current_heads()
    return set(stands_at) == set(context.script.get_heads())


async def convert_tables() -> None:
    """Convert the tables of results that hold rows and are not TimescaleDB's yet, in a
    turn of this run's: an update of another run's would end it. As the server's own role
    where there is one, whose tables they are."""
    url = get_url()

    def tell(said: str) -> None:
        # Not logged: setup.sh shows it, at whatever level the server logs.
        messaging.msg(said, flush=True)

    converted = 0
    if await HypertableCoreService.to_convert(url):
        async with _turn(url, _NOT_CONVERTED):
            try:
                converted = await HypertableCoreService.convert(url, tell)
            except NotConvertedError as refused:
                raise CommandError(str(refused)) from refused
    if converted or await HypertableCoreService.needs_a_start(url):
        tell(_START)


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
            on_version_apply=_progress.finished,
        )
        with context.begin_transaction():
            context.run_migrations()

    upgrade_with_short_locks(connection, run)


# The commands that read the database and write nothing, by the function each runs.
_READS = frozenset({"check", "current", "history"})


def _typed() -> str | None:
    """The command somebody typed. Alembic run by code names none."""
    command = getattr(config.cmd_opts, "cmd", None)
    return None if command is None else str(command[0].__name__)


def only_reads() -> bool:
    """Whether the command typed is known to write nothing. One run by code is taken for
    one that writes."""
    return _typed() in _READS


def _what_to_do() -> str:
    if _progress.ahead:
        return _AHEAD
    if not _progress.migrated:
        return _NOT_KNOWN if _progress.in_doubt else _NO_MIGRATION_DONE
    return _DOWNGRADE_CUT_OFF if _typed() == "downgrade" else _UPGRADE_CUT_OFF


def _exit_status() -> int:
    if _progress.ahead:
        return _EXIT_AHEAD
    if _progress.migrated:
        return _EXIT_CUT_OFF
    return _EXIT_NOT_KNOWN if _progress.in_doubt else _EXIT_NO_MIGRATION_DONE


def _refuse_several_steps() -> None:
    """A run counts such steps from where the database is, and one that missed a lock
    after the first is run again from there: it would go too far."""
    asked = str(getattr(config.cmd_opts, "revision", ""))
    if re.fullmatch(r"[+-]\d+", asked) and abs(int(asked)) > 1:
        raise CommandError(
            f"nothing was done: {asked} counts from where the database is, which is not safe to run again "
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
        connect_args={**tls_arguments(), "server_settings": OWN_LOCK_WAIT},
    )
    _progress.follow(connectable.sync_engine)

    async with connectable.connect() as connection:
        # A revision that rewrites an encrypted column writes under the key
        # configured now, so a key that cannot read what is stored stops the
        # upgrade here, before any revision runs, as it stops the server. A command
        # that only reads (which revision is this database at?) needs no key.
        if not only_reads():
            async with AsyncSession(bind=connection) as session:
                try:
                    await FieldEncryptionCoreService.require_readable_before_migrating(
                        session
                    )
                except KeyNotJudgedError as unread:
                    raise CommandError(f"no migration was done: {unread}") from unread
        await connection.commit()
        try:
            await connection.run_sync(do_run_migrations)
        except Exception as exc:
            if isinstance(exc, CommandError) and _typed() == "upgrade":
                async with (
                    connectable.connect() as asked,
                    AsyncSession(asked) as session,
                ):
                    _progress.ahead = await SchemaRevisionCoreService.is_ahead(session)
            if not only_reads():
                exc.add_note(_what_to_do())
            raise
        # Alembic run by code names no command, and is taken for an upgrade.
        converts = _typed() in (None, "upgrade") and await connection.run_sync(
            _is_at_head
        )
    if converts:
        try:
            await convert_tables()
        except Exception as exc:
            exc.add_note(_what_to_do())
            raise

    await connectable.dispose()


def run_migrations_online() -> None:
    """Online migrations always run via a fresh async engine. A typed command that failed
    says why as alembic does, and by its status whether a migration was done."""
    try:
        try:
            asyncio.run(run_async_migrations())
        except DBAPIError as lost:
            # A command that only reads waits for its turn too, and the update of the
            # run before it ends every session but its own.
            if not (only_reads() and lost.connection_invalidated):
                raise
            asyncio.run(run_async_migrations())
    except Exception as error:
        if only_reads():
            refused = getattr(error, "orig", None)
            if getattr(refused, "sqlstate", "") in _NOBODY_THERE:
                raise CommandError(_nobody_signs_in(refused)) from None
            raise
        if _typed() is None:
            raise
        if isinstance(error, CommandError):
            said = [str(error), *getattr(error, "__notes__", ())]
            with suppress(SystemExit):
                messaging.err(". ".join(said))
        else:
            traceback.print_exc()
        raise SystemExit(_exit_status()) from None


def _nobody_signs_in(refused: object) -> str:
    """PostgreSQL's own words, which name the role and no password; and of the server's
    role, what makes it."""
    said = f"the database lets nobody sign in there: {refused}"
    addresses = settings.database.migrates_as
    if get_url() != addresses.app or addresses.app == addresses.superuser:
        return said
    return (
        f"{said}. It is the role of DATABASE__APP_URL, which `alembic upgrade head` "
        "makes, with its password"
    )


if context.is_offline_mode():
    logger.info("Running migrations in offline mode")
    run_migrations_offline()
else:
    logger.info("Running migrations in online mode")
    run_migrations_online()
