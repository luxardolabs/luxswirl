"""How long a request waits for a lock another write holds."""

from collections.abc import Awaitable, Callable

from sqlalchemy import cast, func, select, text
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.exc import DBAPIError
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
# PostgreSQL lock_not_available: a lock not granted within lock_timeout.
_LOCK_NOT_AVAILABLE = "55P03"


async def within_request_wait[T](
    db: AsyncSession, take: Callable[[], Awaitable[T]]
) -> T | None:
    """Run `take` (statements that wait for locks) waiting at most
    `_REQUEST_WAIT_SHARE` of the transaction's statement timeout, in a
    savepoint on the connection (so nothing pending is flushed ahead of
    it). A transaction under a statement timeout (a request) is refused
    before the timeout cuts it off; one with none (a maintenance job) waits.
    None when the wait ran out: what `take` locked is released, and the
    transaction is usable."""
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
        if _LOCK_NOT_AVAILABLE not in (
            getattr(exc.orig, "sqlstate", None),
            getattr(exc.orig, "pgcode", None),
        ):
            raise
        return None
    return taken
