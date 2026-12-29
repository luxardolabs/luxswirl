"""An advisory lock on each of many ids, taken in their order."""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import Text, cast, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud._request_wait import within_request_wait


async def hold_each(db: AsyncSession, lock_class: int, keys: Collection[UUID]) -> bool:
    """Take `lock_class`'s transaction advisory lock on each of `keys` in id order,
    waiting as `within_request_wait` does; False when the wait ran out (none is then
    held)."""
    if not keys:
        return True

    async def take() -> bool:
        await lock_each(db, lock_class, keys)
        return True

    return await within_request_wait(db, take) is not None


async def lock_each(
    db: AsyncSession,
    lock_class: int,
    keys: Collection[UUID],
    *,
    of_session: bool = False,
) -> None:
    """One statement, however many: `unnest` gives its rows in the array's order, and
    each lock is taken as its row is read. `of_session` takes the connection's own
    locks, not the transaction's."""
    lock = func.pg_advisory_lock if of_session else func.pg_advisory_xact_lock
    ordered = [str(key) for key in sorted(set(keys))]
    each = func.unnest(cast(ordered, ARRAY(Text))).column_valued("key")
    await db.execute(select(lock(lock_class, func.hashtext(each))))
