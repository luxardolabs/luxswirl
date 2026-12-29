"""What must still hold as a transaction commits, or it commits nothing.

A request is signed in once, before its work. It can then wait: for a row another
request holds, or for a form its client sends slowly. What it was let in by (a web
session, an API token) can end meanwhile, and its writes must not outlive that.

So whoever lets a request in leaves the condition with its session, and the condition
is judged again, by the database, as the last thing before each commit. Every wait is
over by then, and nothing a service does to the session (a flush, a refresh, a bulk
delete) can lose it. The one way to take a condition away is `settle`, which judges it
first: a request that ends its own sign-in (a password change) asks that, once it holds
the user's row. One that forgets is refused, so a new path fails safe.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

# Raises when what it stands for no longer holds.
type Condition = Callable[[AsyncSession], Awaitable[None]]

_KEY = "commit_conditions"


def _left_with(db: AsyncSession) -> dict[UUID, Condition]:
    held: dict[UUID, Condition] = db.info.setdefault(_KEY, {})
    return held


def require_at_commit(db: AsyncSession, user_id: UUID, condition: Condition) -> None:
    """Have every commit of `db` from now on judge `condition`, by which `user_id` was
    let in."""
    _left_with(db)[user_id] = condition


async def settle(db: AsyncSession, user_id: UUID) -> None:
    """Judge what `user_id` was let in by now, and no more: for a transaction about to
    end or change it itself. Nothing when `db` serves somebody else."""
    held = _left_with(db)
    condition = held.get(user_id)
    if condition is not None:
        await condition(db)
        del held[user_id]


async def judge(db: AsyncSession) -> None:
    """Raise unless every condition left with `db` still holds: the last thing before
    each commit (`app/db/database.py`). A session that ran no statement has nothing to
    commit, and is asked nothing."""
    if db.in_transaction():
        for condition in list(_left_with(db).values()):
            await condition(db)
