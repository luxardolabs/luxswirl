"""Queries over the links between checks (`checks.depends_on_check_id`).

Each walk is one recursive statement that stops at the longest chain a write may
make, so it ends even on a loop no write of ours stores.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from uuid import UUID

from sqlalchemy import func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import CTE

from app.core.dependency_chain import MAX_DEPENDENCY_CHAIN, DependencyLinks
from app.models.check_model import Check
from app.models.enum_model import CheckType


class CheckDependencyCRUD:
    """Reads chains of dependencies."""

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
        """Those of `check_ids` that exist and take part in dependencies."""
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
        """Every check that takes part in dependencies: all but heartbeats."""
        # unbounded-reads: a picker offers any check, whichever agent it is on
        rows = await db.scalars(
            select(Check).where(Check.check_type != CheckType.HEARTBEAT)
        )
        return rows.all()
