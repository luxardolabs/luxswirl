"""How long a request waits for a lock another write holds."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from sqlalchemy import Integer, String, cast, func, select, text
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

# The share of a transaction's statement timeout it waits for the locks a
# judged write takes (the web pool's 5 s gives 3 s), so a refusal comes before
# the timeout's 500.
_REQUEST_WAIT_SHARE = 0.6
# The transaction's statement timeout in milliseconds, 0 for none.
_STATEMENT_TIMEOUT_MS = select(
    func.extract("epoch", cast(func.current_setting("statement_timeout"), INTERVAL))
    * 1000
)
# The same share of it as this transaction's lock_timeout: 0, none, where it has none.
_WAIT_AS_REQUEST = select(
    func.set_config(
        "lock_timeout",
        cast(
            cast(
                func.extract(
                    "epoch", cast(func.current_setting("statement_timeout"), INTERVAL)
                )
                * 1000
                * _REQUEST_WAIT_SHARE,
                Integer,
            ),
            String,
        ),
        True,
    )
)
# PostgreSQL lock_not_available (one lock not granted within lock_timeout) and
# query_canceled (several, each granted within it, past the statement timeout).
_LOCK_NOT_AVAILABLE = "55P03"
_RAN_OUT = frozenset({_LOCK_NOT_AVAILABLE, "57014"})


class _WaitsRanOut(SQLAlchemyError):
    """The locks a statement takes were not granted in its time, all together."""


def _ran_out(exc: DBAPIError) -> bool:
    """Whether its waits for locks ended a statement that does nothing else."""
    return not _RAN_OUT.isdisjoint(_states(exc))


@asynccontextmanager
async def refused_past_statement_timeout(
    busy: type[Exception],
) -> AsyncIterator[None]:
    """Raise `busy` when the statement inside, which does nothing but take locks, waits
    to the end of its statement timeout: the transaction is then over. No statement
    more, for what every agent sends most: longer than `refused_past_request_wait`
    waits, and the same answer."""
    try:
        yield
    except DBAPIError as exc:
        if not _ran_out(exc):
            raise
        raise busy from None


@asynccontextmanager
async def refused_past_request_wait(
    db: AsyncSession, busy: type[Exception]
) -> AsyncIterator[None]:
    """Have each statement inside wait for a lock as long as `within_request_wait`
    does, and raise `busy` when that ran out: the transaction is then over, for a
    caller that answers with it. Two statements and no savepoint, for what every
    agent's report does."""
    await db.execute(_WAIT_AS_REQUEST)
    try:
        yield
    except DBAPIError as exc:
        if not _ran_out(exc):
            raise
        raise busy from None
    await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))


async def within_request_wait[T](
    db: AsyncSession, take: Callable[[], Awaitable[T]]
) -> T | None:
    """Run `take` (statements that wait for locks) waiting at most
    `_REQUEST_WAIT_SHARE` of the transaction's statement timeout, in a
    savepoint on the connection (so nothing pending is flushed ahead of
    it). A transaction under a statement timeout (a request) is refused
    before the timeout cuts it off; one with none (a maintenance job) waits.
    None when the wait ran out: what `take` locked is released, and the
    transaction is usable. Where every wait is bounded (`every_wait_bounded`), `take`
    is run as any other statement there: a wait that runs out raises."""
    if db.info.get(_BOUNDED):
        try:
            return await take()
        except DBAPIError as exc:
            if not _ran_out(exc):
                raise
            raise _WaitsRanOut from exc
    timeout_ms = int(await db.scalar(_STATEMENT_TIMEOUT_MS) or 0)
    connection = await db.connection()
    try:
        async with connection.begin_nested():
            if timeout_ms:
                wait_ms = int(timeout_ms * _REQUEST_WAIT_SHARE)
                await db.execute(
                    select(func.set_config("lock_timeout", f"{wait_ms}ms", True))
                )
            taken = await take()
            if timeout_ms:
                await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))
    except DBAPIError as exc:
        if not _ran_out(exc):
            raise
        return None
    return taken


# In a session's `info` while every wait of it is bounded.
_BOUNDED = "every_wait_bounded"
# PostgreSQL deadlock_detected: this transaction was ended for another's sake.
_DEADLOCK = "40P01"


@asynccontextmanager
async def every_wait_bounded(db: AsyncSession) -> AsyncIterator[None]:
    """Have every statement inside wait for a lock as long as `within_request_wait`
    does, one with no timeout for ever. One that runs out raises (`waited_out`),
    wherever in the run it is. Used in a savepoint its caller rolls back, which is what
    puts `lock_timeout` back."""
    timeout_ms = int(await db.scalar(_STATEMENT_TIMEOUT_MS) or 0)
    if timeout_ms:
        wait = f"{int(timeout_ms * _REQUEST_WAIT_SHARE)}ms"
        await db.execute(select(func.set_config("lock_timeout", wait, True)))
    db.info[_BOUNDED] = True
    try:
        yield
    finally:
        del db.info[_BOUNDED]


def waited_out(exc: BaseException) -> bool:
    """Whether a statement ended because its wait for a lock ran out."""
    return isinstance(exc, _WaitsRanOut) or _LOCK_NOT_AVAILABLE in _states(exc)


def lost_a_lock(exc: BaseException) -> bool:
    """`waited_out`, or whether it ended to break a deadlock."""
    return waited_out(exc) or _DEADLOCK in _states(exc)


def _states(exc: BaseException) -> tuple[object, object]:
    orig = exc.orig if isinstance(exc, DBAPIError) else None
    return getattr(orig, "sqlstate", None), getattr(orig, "pgcode", None)
