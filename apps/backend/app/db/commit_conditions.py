"""What must still hold as a transaction commits, or it commits nothing.

A request is signed in once, before its work. It can then wait: for a row another
request holds, or for a form its client sends slowly. What it was let in by (a web
session, an API token) can end meanwhile, and its writes must not outlive that.

So whoever lets a request in leaves the condition with its session, and the condition
is judged again, by the database, as the last thing before each commit. What the session
has yet to write is written first: that can wait for a row too, and the commit itself
then has nothing left to wait for. Judging a web session holds its row, so that is the
last row a transaction takes, and no request holds it while it waits for a row another
request of the same session has.

Nothing a service does to the session (a flush, a refresh, a bulk delete) can lose a
condition. The one way to take it away is `settle`, which judges it first: a request
that ends its own sign-in (a password change) asks that, once it holds the user's row.
One that forgets is refused, so a new path fails safe.

A service that commits something for a request in a session of its own is handed what
let the request in (`conditions_of`), never the request's session, and opens its own with
`session_held_to` (`app/db/database.py`).
"""

from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

# Raises when what it stands for no longer holds.
type Condition = Callable[[AsyncSession], Awaitable[None]]
# What let a request in, by the user it let in.
type Conditions = Mapping[UUID, Condition]
# Of what no request asked for.
NO_CONDITIONS: Conditions = MappingProxyType({})

_KEY = "commit_conditions"


def _left_with(db: AsyncSession | Session) -> dict[UUID, Condition]:
    held: dict[UUID, Condition] = db.info.setdefault(_KEY, {})
    return held


def conditions_of(db: AsyncSession | Session) -> Conditions:
    """What each commit of `db` judges, as it is now."""
    return dict(_left_with(db))


def require_at_commit(db: AsyncSession, user_id: UUID, condition: Condition) -> None:
    """Have every commit of `db` from now on judge `condition`, by which `user_id` was
    let in."""
    _left_with(db)[user_id] = condition


def hold_to(db: AsyncSession, conditions: Conditions) -> None:
    """Have every commit of `db`, which does part of what a request asked, judge what let
    that request in."""
    _left_with(db).update(conditions)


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
    each commit, once nothing is left to write (`commit` in `app/db/database.py`). A
    session that neither ran a statement nor changed anything has nothing to commit, and
    is asked nothing."""
    if db.in_transaction():
        for condition in list(_left_with(db).values()):
            await condition(db)
