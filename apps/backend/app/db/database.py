"""
Database session management and connection pooling.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from ssl import SSLContext

from sqlalchemy import NullPool, TextClause, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import QueuePool

from app.core.config import settings
from app.crud.hypertable_crud import (
    AGENT_METRICS,
    CHECK_ARTIFACTS,
    CHECK_RESULTS,
    HypertableCRUD,
    TimeTable,
    conversion,
)
from app.crud.pending_write_crud import PendingWriteCRUD
from app.db.commit_conditions import Conditions, hold_to, judge
from app.db.soft_delete import install_soft_delete
from app.shared.logger import get_logger

logger = get_logger("luxswirl.database")


@dataclass(frozen=True)
class PoolFigures:
    """The connection pool at one moment."""

    # The most connections it may hold: its size and its overflow.
    most: int
    # Held by a request or a job, those being opened for one included.
    in_use: int
    # Open, and free to take.
    idle: int


# How long a job of the database's own waits for a lock that shuts others out: whoever
# comes to the table meanwhile waits behind it. Shorter than a request's statement may
# take (5 s), so that none is cut off, and longer than `deadlock_timeout` (1 s), before
# which an autovacuum gives way to nobody.
JOB_LOCK_WAIT = "2s"
# `bound_job_lock_waits` gives the server's role that wait. The server's own connections
# keep PostgreSQL's default, no limit, and set a shorter wait where one is due.
OWN_LOCK_WAIT = {"lock_timeout": "0"}
# And while a start sets TimescaleDB up, where only the lock is limited.
SETUP_LOCK_WAIT = "5s"


def tls_arguments() -> dict[str, SSLContext]:
    """What every connection to the database gives its driver for TLS. Nothing where
    `DATABASE__TLS` is off: the address then says, or the driver's own default does."""
    context = settings.database.tls_context
    return {} if context is None else {"ssl": context}


# The engine and the ONE session maker every session in the app comes from, built
# at import. Building them opens no connection: the pool connects on first use.
# Every importer holds this same maker object, which is what lets the test harness
# (luxarch's test-db-bound block) bind it to each test's rolled-back transaction.
#
# statement_timeout + idle_in_transaction_session_timeout are belt-and-suspenders
# for the "web routes commit fast" rule. Any web handler that accidentally holds a
# transaction longer than 5s gets killed before it can block other UI requests.
# The maintenance worker borrows from this same pool but issues
# `SET LOCAL ... = 0` per transaction to lift the limits for cascading mutations.
engine: AsyncEngine = create_async_engine(
    str(settings.database.url),
    echo=settings.database.echo,
    pool_size=settings.database.pool_size,
    max_overflow=settings.database.max_overflow,
    pool_pre_ping=settings.database.pool_pre_ping,
    pool_recycle=3600,
    # A failed statement's error text, and so every log line and 500 built from
    # it, carries the SQL but never its bound values: a write binds key hashes,
    # connection strings and scripts.
    hide_parameters=True,
    connect_args={
        **tls_arguments(),
        "server_settings": {
            "statement_timeout": "5000",
            "idle_in_transaction_session_timeout": "30000",
            **OWN_LOCK_WAIT,
        },
    },
)

AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)
# Every ORM read through these sessions hides soft-deleted rows (relationship
# loads included); a read that must see them says include_deleted=True.
install_soft_delete(AsyncSessionLocal)


def get_engine() -> AsyncEngine:
    """
    The global database engine.

    Returns:
        AsyncEngine instance
    """
    return engine


def pool_figures() -> PoolFigures:
    """How full the global engine's connection pool is, read without a connection.

    Raises:
        TypeError: the engine has another kind of pool, which has no size.
    """
    pool = get_engine().pool
    if not isinstance(pool, QueuePool):
        msg = f"the engine's pool is a {type(pool).__name__}, which has no size"
        raise TypeError(msg)
    return PoolFigures(
        most=pool.size() + settings.database.max_overflow,
        in_use=pool.checkedout(),
        idle=pool.checkedin(),
    )


async def connected_within(session: AsyncSession, seconds: float) -> bool:
    """Whether `session` has its connection within `seconds`, for a caller that has
    something to say without one and nobody who waits as long as the pool allows.
    A database that refuses the connection raises, as at any first statement."""
    try:
        async with asyncio.timeout(seconds):
            await session.connection()
    except TimeoutError, PoolTimeoutError:
        return False
    return True


def get_session_maker() -> async_sessionmaker[AsyncSession]:
    """
    The global session maker.

    Returns:
        async_sessionmaker instance
    """
    return AsyncSessionLocal


async def _commit(session: AsyncSession) -> None:
    """Commit `session`, unless what let its request in no longer holds. What it has yet
    to write is written before that is judged, since it can wait for a row."""
    await PendingWriteCRUD.write(session)
    await judge(session)
    await session.commit()


async def get_db() -> AsyncGenerator[AsyncSession]:
    """
    Dependency to get a database session.

    Yields:
        AsyncSession instance

    Example:
        @router.get("/agents")
        async def list_agents(db: AsyncSession = Depends(get_db, scope="function")):
            ...
    """
    session_maker = get_session_maker()
    async with session_maker() as session:
        try:
            yield session
            await _commit(session)
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def end_request_transaction(session: AsyncSession) -> None:
    """Commit what the request has done so far (its sign-in, say), before it waits on
    something that takes no part in it: a job an admin runs and waits for.

    The connection goes back to the pool while it waits, and the database has no
    idle transaction of its own to end after 30 seconds, which would answer the
    request with an error. The session begins another transaction at its next use,
    which `get_db()` commits as ever.
    """
    await _commit(session)


@asynccontextmanager
async def worker_session() -> AsyncGenerator[AsyncSession]:
    """The background worker's equivalent of `get_db()`.

    Background tasks (the maintenance worker) run outside the FastAPI request
    lifecycle, so they have no `get_db()` wrapping their unit of work. This is
    that boundary: one transaction per `async with`, committed on clean exit and
    rolled back on exception — so worker helpers and the core services they call
    stay commit-free, exactly like the request path.

    Example:
        async with worker_session() as db:
            await MaintenanceJobCoreService.mark_running(db, job.id)
    """
    session_maker = get_session_maker()
    async with session_maker() as session:
        try:
            yield session
            await _commit(session)
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def session_held_to(conditions: Conditions) -> AsyncGenerator[AsyncSession]:
    """A `worker_session` for part of what a request asked, committed before the request
    ends: its commit is refused as the request's own is, once what let the request in
    (`commit_conditions.conditions_of`) no longer holds.

    Example:
        async with session_held_to(let_in_by) as db:
            await take_the_lease(db, job_key)
    """
    async with worker_session() as db:
        hold_to(db, conditions)
        yield db


# Where a superuser's session looks up a name that no schema is given with: PostgreSQL's
# own functions, operators and types alone. The server's role may make others in
# LuxSwirl's schema, and one that fits a statement better would run with every right.
ONLY_POSTGRES_OWN = "pg_catalog, pg_temp"


@asynccontextmanager
async def one_off_connection(
    url: str, *, as_superuser: bool = False
) -> AsyncGenerator[AsyncConnection]:
    """A connection to an address of its own, for a command that signs in as somebody
    else than the server. One and the same until the caller is done with it.

    `as_superuser` is for an address that may be the database's superuser's: from its
    first statement on, the session finds what is PostgreSQL's own alone.
    """
    options = {
        **OWN_LOCK_WAIT,
        **({"search_path": ONLY_POSTGRES_OWN} if as_superuser else {}),
    }
    own = create_async_engine(
        url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={**tls_arguments(), "server_settings": options},
    )
    try:
        async with own.connect() as connection:
            yield connection
    finally:
        await own.dispose()


@asynccontextmanager
async def one_off_session(
    url: str, *, as_superuser: bool = False
) -> AsyncGenerator[AsyncSession]:
    """A session on a connection of its own (`one_off_connection`). The caller commits."""
    async with (
        one_off_connection(url, as_superuser=as_superuser) as connection,
        AsyncSession(connection, expire_on_commit=False) as session,
    ):
        yield session


@asynccontextmanager
async def one_off_transaction(
    url: str, *, as_superuser: bool = False
) -> AsyncGenerator[AsyncSession]:
    """`one_off_session` for one piece of work, committed as it ends well."""
    async with one_off_session(url, as_superuser=as_superuser) as session:
        yield session
        await session.commit()


async def init_db() -> None:
    """
    Initialize TimescaleDB hypertables, compression, retention, continuous aggregates.

    Table schema is owned by Alembic (`alembic upgrade head` runs once at
    deploy, before the server starts on the new image). This function only
    handles TimescaleDB-specific runtime state, which is idempotent.
    """
    await bound_job_lock_waits(get_engine())
    await init_timescale(get_engine())


async def bound_job_lock_waits(engine: AsyncEngine) -> None:
    """Have TimescaleDB's jobs on LuxSwirl's tables give up on a lock after
    `JOB_LOCK_WAIT`, and try again later.

    To drop or compress a chunk one takes a lock that shuts everybody out, on `checks`
    and `agents` too, which the chunks refer to. A backup keeps it from that lock for as
    long as it lasts, and every read of the table queues behind the job. TimescaleDB has
    no setting for that wait, but its workers sign in as the role that owns the job, and
    take the settings that the role has in this database. So it is set there, at each
    start: a database that was moved or restored has it again.
    """
    try:
        async with engine.begin() as conn:
            await conn.execute(
                select(func.set_config("luxswirl.job_lock_wait", JOB_LOCK_WAIT, True))
            )
            await conn.execute(
                text(
                    """
                    DO $$
                    DECLARE wait text := current_setting('luxswirl.job_lock_wait');
                    BEGIN
                        IF EXISTS (SELECT 1 FROM pg_extension
                                   WHERE extname = 'timescaledb')
                           AND NOT EXISTS (
                               SELECT 1 FROM pg_db_role_setting s
                               JOIN pg_database d ON d.oid = s.setdatabase
                               JOIN pg_roles r ON r.oid = s.setrole
                               WHERE d.datname = current_database()
                                 AND r.rolname = current_user
                                 AND 'lock_timeout=' || wait = ANY(s.setconfig))
                        THEN
                            EXECUTE format(
                                'ALTER ROLE %I IN DATABASE %I SET lock_timeout = %L',
                                current_user, current_database(), wait);
                        END IF;
                    END $$
                    """
                )
            )
    # swallowed-exceptions: the jobs do their work without it, and the server its own.
    except DBAPIError:
        logger.warning(
            "TimescaleDB's jobs have no limit to how long they wait for a lock: one that "
            "meets a backup holds up whoever reads the table",
            exc_info=True,
        )


# `if_not_exists` takes only a policy with the same window for the same one, and the
# windows are fitted to the results' retention: a policy is added where none is.
_WITHOUT_REFRESH_POLICY = """
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM timescaledb_information.jobs j
                    JOIN timescaledb_information.continuous_aggregates a
                      ON (j.hypertable_schema, j.hypertable_name) IN (
                          (a.view_schema, a.view_name),
                          (a.materialization_hypertable_schema,
                           a.materialization_hypertable_name)
                      )
                    WHERE j.proc_name = 'policy_refresh_continuous_aggregate'
                      AND (a.view_schema, a.view_name) = (
                          SELECT n.nspname, c.relname FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE c.oid = CAST(CAST(:aggregate AS text) AS regclass))
                )
"""


def _timescale_steps(keep: timedelta) -> tuple[tuple[str, TextClause], ...]:
    """The TimescaleDB setup, in order: what the log says of each step, and its
    statement. Each is safe to run again, as every start does. A table that holds rows
    before it is converted is refused here: `alembic upgrade` converts it with them
    (`HypertableCoreService`).

    Args:
        keep: How long check results are kept where no policy says so yet.
    """
    return (
        # Convert check_results to hypertable if not already
        (
            "Created TimescaleDB hypertable for check_results",
            conversion(CHECK_RESULTS, with_rows=False),
        ),
        # Convert agent_metrics to hypertable
        (
            "Created TimescaleDB hypertable for agent_metrics",
            conversion(AGENT_METRICS, with_rows=False),
        ),
        # Add retention policy for agent_metrics (30 days)
        (
            "Added retention policy for agent_metrics: 30 days",
            text(
                """
                SELECT add_retention_policy('agent_metrics',
                    INTERVAL '30 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
        # notification_logs is a plain table (audit log, not metrics) —
        # retention via the cleanup_notification_logs DELETE job.
        # Convert check_artifacts to hypertable
        # Note: No FK to check_results - both are hypertables with matching retention
        (
            "Created TimescaleDB hypertable for check_artifacts",
            conversion(CHECK_ARTIFACTS, with_rows=False),
        ),
        # Enable compression on check_artifacts
        (
            "Enabled compression on check_artifacts hypertable",
            text(
                """
                ALTER TABLE check_artifacts SET (
                    timescaledb.compress,
                    timescaledb.compress_segmentby = 'check_id',
                    timescaledb.compress_orderby = 'created_at DESC'
                )
                """
            ),
        ),
        # Add compression policy for check_artifacts (7 days)
        (
            "Added compression policy for check_artifacts: 7 days",
            text(
                """
                SELECT add_compression_policy('check_artifacts',
                    INTERVAL '7 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
        # Add retention policy for check_artifacts (30 days)
        (
            "Added retention policy for check_artifacts: 30 days",
            text(
                """
                SELECT add_retention_policy('check_artifacts',
                    INTERVAL '30 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
        # Create continuous aggregates for 5-minute rollups
        (
            "Created continuous aggregate: check_results_5min",
            text(
                """
                CREATE MATERIALIZED VIEW IF NOT EXISTS check_results_5min
                WITH (timescaledb.continuous) AS
                SELECT
                    time_bucket('5 minutes', timestamp) AS bucket,
                    agent_id,
                    check_id,
                    COUNT(*) as total_checks,
                    SUM(CASE WHEN success THEN 1 ELSE 0 END) as successful_checks,
                    AVG(latency_ms) as avg_latency_ms,
                    MIN(latency_ms) as min_latency_ms,
                    MAX(latency_ms) as max_latency_ms,
                    PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY latency_ms) as p50_latency_ms,
                    PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms) as p95_latency_ms,
                    PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY latency_ms) as p99_latency_ms
                FROM check_results
                GROUP BY bucket, agent_id, check_id
                WITH NO DATA
                """
            ),
        ),
        # Add refresh policy for 5-minute aggregates
        (
            "Added refresh policy for check_results_5min",
            text(
                """
                SELECT add_continuous_aggregate_policy('check_results_5min',
                    start_offset => INTERVAL '1 hour',
                    end_offset => INTERVAL '5 minutes',
                    schedule_interval => INTERVAL '5 minutes',
                    if_not_exists => TRUE
                )
                """
                + _WITHOUT_REFRESH_POLICY
            ).bindparams(aggregate="check_results_5min"),
        ),
        # Create hourly continuous aggregate
        (
            "Created continuous aggregate: check_results_hourly",
            text(
                """
                CREATE MATERIALIZED VIEW IF NOT EXISTS check_results_hourly
                WITH (timescaledb.continuous) AS
                SELECT
                    check_id,
                    time_bucket('1 hour', timestamp) AS bucket,
                    COUNT(*) as check_count,
                    AVG(latency_ms) as avg_latency,
                    MIN(latency_ms) as min_latency,
                    MAX(latency_ms) as max_latency,
                    SUM(CASE WHEN success THEN 1 ELSE 0 END)::float / COUNT(*) * 100 as success_rate,
                    MAX(timestamp) as last_check_time
                FROM check_results
                GROUP BY check_id, bucket
                WITH NO DATA
                """
            ),
        ),
        # Add refresh policy for hourly aggregates
        (
            "Added refresh policy for check_results_hourly",
            text(
                """
                SELECT add_continuous_aggregate_policy('check_results_hourly',
                    start_offset => INTERVAL '7 days',
                    end_offset => INTERVAL '1 hour',
                    schedule_interval => INTERVAL '1 hour',
                    if_not_exists => TRUE
                )
                """
                + _WITHOUT_REFRESH_POLICY
            ).bindparams(aggregate="check_results_hourly"),
        ),
        # Create daily continuous aggregate
        (
            "Created continuous aggregate: check_results_daily",
            text(
                """
                CREATE MATERIALIZED VIEW IF NOT EXISTS check_results_daily
                WITH (timescaledb.continuous) AS
                SELECT
                    check_id,
                    time_bucket('1 day', timestamp) AS bucket,
                    COUNT(*) as check_count,
                    SUM(CASE WHEN success THEN 1 ELSE 0 END)::float / COUNT(*) * 100 as uptime_percent,
                    AVG(latency_ms) as avg_latency,
                    MIN(latency_ms) as min_latency,
                    MAX(latency_ms) as max_latency,
                    SUM(CASE WHEN NOT success THEN 1 ELSE 0 END) as failure_count,
                    MAX(timestamp) as last_check_time
                FROM check_results
                GROUP BY check_id, bucket
                WITH NO DATA
                """
            ),
        ),
        # Add refresh policy for daily aggregates
        (
            "Added refresh policy for check_results_daily",
            text(
                """
                SELECT add_continuous_aggregate_policy('check_results_daily',
                    start_offset => INTERVAL '30 days',
                    end_offset => INTERVAL '1 day',
                    schedule_interval => INTERVAL '1 day',
                    if_not_exists => TRUE
                )
                """
                + _WITHOUT_REFRESH_POLICY
            ).bindparams(aggregate="check_results_daily"),
        ),
        # Enable compression on check_results hypertable
        # Compression provides 80-90% space savings using columnar storage
        # Segmented by check_id for efficient querying of single checks
        # Ordered by timestamp DESC for optimal time-series queries
        (
            "Enabled compression on check_results hypertable",
            text(
                """
                ALTER TABLE check_results SET (
                    timescaledb.compress,
                    timescaledb.compress_segmentby = 'check_id',
                    timescaledb.compress_orderby = 'timestamp DESC'
                )
                """
            ),
        ),
        # Add compression policy (compress chunks older than 7 days)
        #
        # IMPORTANT: Compressed chunks are READ-ONLY!
        # Once compressed, you cannot INSERT, UPDATE, or DELETE data.
        # Attempts to insert into compressed chunks will fail with:
        #   ERROR: cannot insert into compressed chunk
        #
        # The 7-day delay exists to allow:
        #   1. Late-arriving data from offline agents (stored reports replay)
        #   2. Agent backlog processing when reconnecting after downtime
        #   3. Manual data corrections/updates if needed
        #   4. Avoid decompression overhead (seconds per chunk, but wastes space until re-compressed)
        #
        # Trade-off: Recent data (0-7 days) stays uncompressed and writable,
        # older data (7+ days) gets compressed for 80-90% space savings.
        #
        # If agent is offline > 7 days: Late data is rejected with error.
        # See DATABASE.md for monitoring recommendations and manual decompression procedure.
        (
            "Added compression policy: compress after 7 days",
            text(
                """
                SELECT add_compression_policy('check_results',
                    INTERVAL '7 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
        # Add retention policy for check_results (90 days default)
        (
            "Added retention policy for check_results",
            text(
                """
                SELECT add_retention_policy('check_results',
                    CAST(:keep AS interval),
                    if_not_exists => TRUE
                )
                """
            ).bindparams(keep=keep),
        ),
        # Add retention policy for hourly aggregates (365 days)
        (
            "Added retention policy for check_results_hourly: 365 days",
            text(
                """
                SELECT add_retention_policy('check_results_hourly',
                    INTERVAL '365 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
        # Add retention policy for daily aggregates (1825 days / 5 years)
        (
            "Added retention policy for check_results_daily: 1825 days (5 years)",
            text(
                """
                SELECT add_retention_policy('check_results_daily',
                    INTERVAL '1825 days',
                    if_not_exists => TRUE
                )
                """
            ),
        ),
    )


# Where the log sends whoever runs a server whose tables wait for their conversion.
_CONVERT = (
    "run ./setup.sh, or, without Docker, `python -m alembic upgrade head` in "
    "apps/backend, and then restart the server"
)


async def _holds_rows(conn: AsyncConnection, of: TimeTable) -> bool:
    """Whether a table that is not converted holds rows. One that cannot be read in time
    does: what keeps it is most likely its conversion."""
    try:
        async with conn.begin_nested():
            return await HypertableCRUD.has_rows(conn, of)
    # swallowed-exceptions: the answer goes in the log alone, and ends no start.
    except DBAPIError:
        return True


async def _say_what_is_missing(conn: AsyncConnection, *, has_timescale: bool) -> None:
    """An ERROR for what this start could not set up and the pages or the disk need."""
    waiting = []
    if has_timescale:
        for of in await HypertableCRUD.not_converted(conn):
            if await _holds_rows(conn, of):
                waiting.append(of.name)
    if not (has_timescale and await HypertableCRUD.has_hourly_aggregate(conn)):
        logger.error(
            "check_results_hourly is missing: the dashboard, the status pages and "
            "every uptime figure fail without it. It needs the TimescaleDB "
            "extension in this database, in the Community edition, and the results "
            "stored so far converted for it. Once the extension is there, %s: results "
            "stored meanwhile are taken along",
            _CONVERT,
            extra={"has_timescaledb": has_timescale, "not_converted": waiting},
        )
    elif waiting:
        logger.error(
            "%s took rows before TimescaleDB was set up, so nothing old is deleted "
            "there: %s",
            " and ".join(waiting),
            _CONVERT,
            extra={"has_timescaledb": has_timescale, "not_converted": waiting},
        )


async def init_timescale(engine: AsyncEngine) -> None:
    """The TimescaleDB runtime state, against a GIVEN engine.

    Split out from init_db so the test harness can run the real thing against
    the throwaway database instead of keeping its own copy of the hypertable
    list. That copy had drifted — it named `notification_logs`, which this
    function deliberately does not convert — and because the fixture wrapped
    every conversion in a blanket suppress, the drift was invisible until three
    /database-health routes started returning 500 for no stated reason. A second
    description of the same DDL is the bug; there is now one.

    Takes the engine rather than reading settings so the caller decides which
    database it is, which is the whole point for a suite whose dedicated
    TEST_DATABASE_URL must never be overridable by the app's own variable.
    """
    logger.info("Initializing TimescaleDB extensions")

    async with engine.begin() as conn:
        # Check if TimescaleDB extension exists
        result = await conn.execute(
            text("SELECT COUNT(*) FROM pg_extension WHERE extname = 'timescaledb'")
        )
        row = result.fetchone()
        has_timescale = row is not None and row[0] > 0

        if has_timescale:
            logger.info("TimescaleDB extension detected")
            # An aggregate over many chunks takes as long as they need; a lock, no
            # longer than any statement of the server's.
            await conn.execute(
                select(
                    func.set_config("statement_timeout", "0", True),
                    func.set_config("lock_timeout", SETUP_LOCK_WAIT, True),
                )
            )

            keep = timedelta(days=settings.server.first_retention_days)
            for done, statement in _timescale_steps(keep):
                # Its own savepoint: a refused step undoes itself alone, never the
                # steps already logged as done.
                try:
                    async with conn.begin_nested():
                        await conn.execute(statement)
                # swallowed-exceptions: one step refused (a lock not free in time, a
                # table that holds rows, a TimescaleDB edition without compression,
                # retention or continuous aggregates) stops no other, and the next
                # start tries it again. What cannot be done without is asked for below.
                except Exception:
                    logger.warning(
                        "TimescaleDB setup step failed",
                        exc_info=True,
                        extra={"step": done},
                    )
                else:
                    logger.info(done)
        await _say_what_is_missing(conn, has_timescale=has_timescale)

    logger.info("Database initialization complete")


async def close_db() -> None:
    """
    Close database connections.

    This should be called on application shutdown.
    """
    logger.info("Closing database connections")
    await engine.dispose()
    logger.info("Database connections closed")


async def check_db_health() -> bool:
    """
    Check database health.

    Returns:
        True if database is healthy, False otherwise
    """
    try:
        engine = get_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    # swallowed-exceptions: returning False IS the contract — a health check
    # reports unhealthy rather than raising at its caller.
    except Exception:
        logger.exception("Database health check failed")
        return False
