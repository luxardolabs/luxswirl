"""Queries over the links between checks (`checks.depends_on_check_id`).

Each walk is one recursive statement that stops at the longest chain a write may
make, so it ends even on a loop no write of ours stores.
"""

from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import Integer, cast, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import CTE

from app.core.dependency_chain import MAX_DEPENDENCY_CHAIN, DependencyLinks
from app.core.exceptions import CheckBusyException
from app.crud._advisory_locks import lock_each
from app.crud._request_wait import lost_a_lock, within_request_wait
from app.models.check_model import Check
from app.models.enum_model import CheckType

# The first key of the dependency lock (`hold_dependency`). Any constant works that is no
# other lock's first key.
_CHECK_DEPENDENCY_LOCK_CLASS = 1_826_301_561
# The first key of a dependency slot's lock: each check is in one of so many slots, by
# its id. A write of a few checks shares their slots and holds each check; one of more
# holds their slots alone. The database's table of locks, about 6,400 on a small host,
# then has room for the 30 connections of the pool at once.
_DEPENDENCY_SLOT_LOCK_CLASS = 1_826_301_575
_DEPENDENCY_SLOTS = 1_024
_FEW_CHECKS = 128
# The same for a write that holds `CheckCRUD.hold_bulk_check_writes`, one at a time.
_FEW_CHECKS_OF_A_BULK_WRITE = 1_024
# The chain lock (`hold_dependency_chains`): one lock for the whole server, its
# two keys this class and 0.
_DEPENDENCY_CHAINS_LOCK_CLASS = 1_826_301_572
_DEPENDENCY_CHAINS_KEY = 0


class CheckDependencyCRUD:
    """Reads chains of dependencies, and holds them for a write."""

    @staticmethod
    async def links(db: AsyncSession) -> DependencyLinks:
        """Every link there is, as committed now."""
        # unbounded-reads: a picker offers a check by the whole of its chain, up and down, and an import judges its links on all of them
        rows = await db.execute(
            select(Check.id, Check.depends_on_check_id).where(
                Check.depends_on_check_id.is_not(None)
            )
        )
        return DependencyLinks({child: parent for child, parent in rows if parent})

    @staticmethod
    async def ancestor_ids(db: AsyncSession, check_id: UUID) -> list[UUID]:
        """What the check depends on, nearest first; never itself, even in a loop
        no write of ours stores."""
        up = CheckDependencyCRUD._up(check_id)
        rows = await db.execute(
            select(up.c.id).where(up.c.id != check_id).order_by(up.c.steps)
        )
        # A loop comes round again; each check is named once.
        return list(dict.fromkeys(rows.scalars()))

    @staticmethod
    async def ancestors(db: AsyncSession, check_id: UUID) -> list[Check]:
        """`ancestor_ids`' checks, with their agent, nearest first."""
        up = CheckDependencyCRUD._up(check_id)
        rows = await db.scalars(
            select(Check)
            .join(up, up.c.id == Check.id)
            .where(Check.id != check_id)
            .order_by(up.c.steps)
        )
        return list(dict.fromkeys(rows))

    @staticmethod
    async def with_ancestors(db: AsyncSession, check_id: UUID) -> list[Check]:
        """The check and what it depends on, nearest first."""
        check = await db.get(Check, check_id)
        if check is None:
            return []
        return [check, *await CheckDependencyCRUD.ancestors(db, check_id)]

    @staticmethod
    def _up(check_id: UUID) -> CTE:
        """What the check depends on, each with its distance."""
        up = (
            select(Check.depends_on_check_id.label("id"), literal(1).label("steps"))
            .where(Check.id == check_id, Check.depends_on_check_id.is_not(None))
            .cte("up", recursive=True)
        )
        above = aliased(Check)
        return up.union_all(
            select(above.depends_on_check_id, up.c.steps + 1)
            .join(up, above.id == up.c.id)
            .where(
                above.depends_on_check_id.is_not(None),
                up.c.steps < MAX_DEPENDENCY_CHAIN,
            )
        )

    @staticmethod
    async def descendant_ids(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Every check that depends on one of `check_ids`, at any distance."""
        if not check_ids:
            return set()
        down = CheckDependencyCRUD._down(check_ids)
        # unbounded-reads: what one outage or one window covers is every check below
        return set(await db.scalars(select(down.c.id).where(down.c.steps > 0)))

    @staticmethod
    async def names_of(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, str]:
        """The names of `check_ids`, by id."""
        if not check_ids:
            return {}
        rows = await db.execute(
            select(Check.id, Check.display_name).where(Check.id.in_(check_ids))
        )
        return {row.id: row.display_name for row in rows}

    @staticmethod
    async def height(db: AsyncSession, check_id: UUID) -> int:
        """How many checks the longest chain from `check_id` down holds, itself
        included; a loop back to it ends there."""
        down = CheckDependencyCRUD._down([check_id], back_to=check_id)
        return int(await db.scalar(select(func.max(down.c.steps))) or 0) + 1

    @staticmethod
    def _down(check_ids: Collection[UUID], *, back_to: UUID | None = None) -> CTE:
        """The checks and all that depend on them, each with its distance; the walk
        does not go on through `back_to` again."""
        down = (
            select(Check.id.label("id"), literal(0).label("steps"))
            .where(Check.id.in_(set(check_ids)))
            .cte("down", recursive=True)
        )
        below = aliased(Check)
        further = (
            select(below.id, down.c.steps + 1)
            .join(down, below.depends_on_check_id == down.c.id)
            .where(down.c.steps < MAX_DEPENDENCY_CHAIN)
        )
        if back_to is not None:
            further = further.where(below.id != back_to)
        return down.union_all(further)

    @staticmethod
    async def move(db: AsyncSession, parents: Mapping[UUID, UUID]) -> None:
        """Have each check, its row held, depend on what `parents` gives it. The
        session's copies are not brought up to date."""
        if parents:
            await db.execute(
                update(Check),
                [
                    {"id": check_id, "depends_on_check_id": parent_id}
                    for check_id, parent_id in parents.items()
                ],
                execution_options={"synchronize_session": None},
            )

    @staticmethod
    async def synthetic_among(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Those of `check_ids` that are synthetic."""
        if not check_ids:
            return set()
        return set(
            await db.scalars(
                select(Check.id).where(
                    Check.id.in_(check_ids), Check.check_type == CheckType.SYNTHETIC
                )
            )
        )

    @staticmethod
    async def linkable_among(db: AsyncSession, check_ids: Iterable[UUID]) -> set[UUID]:
        """Those of `check_ids` that exist and may be a parent: any check but a heartbeat."""
        asked = set(check_ids)
        if not asked:
            return set()
        return set(
            await db.scalars(
                select(Check.id).where(
                    Check.id.in_(asked), Check.check_type != CheckType.HEARTBEAT
                )
            )
        )

    @staticmethod
    async def list_linkable(db: AsyncSession) -> Sequence[Check]:
        """Every check a picker offers, as a parent or a dependent: all but
        heartbeats, which are no parent and set their own."""
        # unbounded-reads: a picker offers any check, whichever agent it is on
        rows = await db.scalars(
            select(Check).where(Check.check_type != CheckType.HEARTBEAT)
        )
        return rows.all()

    # ── Locks a write of dependencies takes ───────────────────────────────────

    @staticmethod
    async def hold_dependency(
        db: AsyncSession,
        check_ids: Collection[UUID],
        *,
        in_bulk_write: bool = False,
        of_session: bool = False,
    ) -> bool:
        """Take the transaction's dependency lock on each of `check_ids`, in id
        order: every write that makes a check depend on a parent holds it on
        both, and every delete of a check on that check, before any row, so
        neither waits for a row while the other waits for its own. Whether the
        link makes a valid chain is judged under `hold_dependency_chains`. A
        request waits for it at most part of its statement timeout; False when
        that wait ran out.

        Past `_FEW_CHECKS` of them (more for `in_bulk_write`, whose caller holds
        `CheckCRUD.hold_bulk_check_writes`) it is the lock of each one's slot, held against
        every check of the slot: such a write also keeps out some that name none of
        its checks. `of_session` is `dependency_held_for`'s."""
        if not check_ids:
            return True
        few = _FEW_CHECKS_OF_A_BULK_WRITE if in_bulk_write else _FEW_CHECKS
        is_few = len(set(check_ids)) <= few
        if of_session:
            lock = func.pg_advisory_lock_shared if is_few else func.pg_advisory_lock
        else:
            lock = (
                func.pg_advisory_xact_lock_shared
                if is_few
                else func.pg_advisory_xact_lock
            )
        # The low bits of a random id.
        slots = sorted({check_id.int % _DEPENDENCY_SLOTS for check_id in check_ids})

        async def take() -> bool:
            slot = func.unnest(cast(slots, ARRAY(Integer))).column_valued("slot")
            await db.execute(select(lock(_DEPENDENCY_SLOT_LOCK_CLASS, slot)))
            if is_few:
                await lock_each(
                    db,
                    _CHECK_DEPENDENCY_LOCK_CLASS,
                    check_ids,
                    of_session=of_session,
                )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    @asynccontextmanager
    async def dependency_held_for(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> AsyncIterator[None]:
        """The dependency lock on `check_ids` for the block alone, for a long write
        that needs it only until it holds its rows: a transaction gives a lock of its
        own back at its end alone, so these are the connection's. One whose block
        fails is closed, which gives them back; one that lost a wait for a lock
        (`lost_a_lock`) goes on, for a caller that undoes its own savepoint.

        Raises:
            CheckBusyException: Another write holds one past a request's wait.
        """
        connection = await db.connection()
        is_held = False
        lost: SQLAlchemyError | None = None
        try:
            try:
                async with db.begin_nested():
                    is_held = await CheckDependencyCRUD.hold_dependency(
                        db, check_ids, of_session=True
                    )
                    if is_held:
                        yield
            except SQLAlchemyError as exc:
                if not lost_a_lock(exc):
                    raise
                lost = exc
            # A wait that ran out keeps those it got before.
            await db.execute(select(func.pg_advisory_unlock_all()))
        except BaseException:
            await connection.invalidate()
            raise
        if lost is not None:
            raise lost
        if not is_held:
            raise CheckBusyException()

    @staticmethod
    async def hold_dependency_chains(db: AsyncSession) -> bool:
        """Take the transaction's chain lock: one lock for the server, held by
        every write that adds a link between checks from just before it is judged
        to the transaction's end, so it is judged on every link there is or can
        be: two writes that share no check can still close a loop between them.

        It is the LAST lock such a write takes, after the dependency locks and
        the rows (the parents' FOR KEY SHARE included): its holder then waits at
        most for its own agent's row, whose holders never wait for this one. A
        write that only takes links away (a detach, a delete) breaks no chain and
        never takes it. A request waits for it at most part of its statement
        timeout; False when that wait ran out."""

        async def take() -> bool:
            await db.execute(
                select(
                    func.pg_advisory_xact_lock(
                        _DEPENDENCY_CHAINS_LOCK_CLASS, _DEPENDENCY_CHAINS_KEY
                    )
                )
            )
            return True

        return await within_request_wait(db, take) is not None
