"""
Check dependency core service - which checks depend on which.

A check may depend on one parent check, which may depend on one of its own:
while any enabled check above it is down, a check's notifications are held. A
chain never loops and holds at most `MAX_DEPENDENCY_CHAIN` checks.
"""

from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependency_chain import chain_refusal, told_moves
from app.core.exceptions import (
    CheckBusyException,
    ValidationException,
)
from app.core.synthetic_guard import (
    SYNTHETIC,
    require_admin_actor,
)
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.db import conditions_of, session_held_to
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode, CheckType
from app.schemas.check_dependency_schema import DependencyInfo
from app.schemas.check_schema import (
    CheckInDB,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.logger import get_logger

_NEVER_A_PARENT = "No check can depend on a heartbeat"
_SET_ON_ITSELF = "What a heartbeat depends on is set on the heartbeat itself"

logger = get_logger("luxswirl.services.check_dependency")


class CheckDependencyCoreService:
    """Read and change the dependencies between checks."""

    @staticmethod
    @spanned()
    async def count_dependents_bulk(
        db: AsyncSession, parent_check_ids: list[UUID]
    ) -> dict[UUID, int]:
        return await CheckCRUD.count_dependents_bulk(db, parent_check_ids)

    @staticmethod
    @spanned()
    async def set_dependents(
        db: AsyncSession,
        parent_check_id: UUID,
        child_check_ids: list[UUID],
        *,
        actor_is_admin: bool,
        detachable: Collection[UUID] | None = None,
    ) -> tuple[int, int]:
        """Replace the set of children that depend on a parent. With `detachable`,
        only those can be detached: any other child it has stays. Its heartbeats are no
        part of the set and stay: the callers' lists do not name them.

        Returns (added, removed). Children that already have a different parent
        are reparented to this one, and keep the checks that depend on them. One
        this parent depends on, or whose own chain would not fit under it, is
        refused.
        """
        desired = set(child_check_ids)
        if parent_check_id in desired:
            raise ValidationException("A check cannot depend on itself")

        # Every child this may attach or detach judged as committed under its
        # agent's synthetic guard, its row held in id order to the
        # transaction's end, so a retype to synthetic in flight is waited for
        # and the child cannot move to another agent before the write; the
        # parent held with them when a child is attached (its foreign key reads
        # the parent). A child kept as it is is written nothing and read as
        # stored, unheld, so a delete of the parent never waits on this.
        listed = {
            c.id
            for c in await CheckCRUD.list_dependents(db, parent_check_id)
            if c.check_type != CheckType.HEARTBEAT
        }
        if detachable is not None:
            desired |= listed.difference(detachable)
        written = desired ^ listed
        attaching = bool(desired - listed)
        guarded = await CheckCRUD.agent_ids_of(db, written)
        if not await CheckCRUD.hold_synthetic_guard(db, guarded):
            raise CheckBusyException()
        # An attach takes the dependency lock of the parent and the children it
        # may attach before their rows, as a delete of one of them does.
        if attaching and not await CheckDependencyCRUD.hold_dependency(
            db, {parent_check_id} | (desired - listed)
        ):
            raise CheckBusyException()
        rows = await CheckCRUD.hold_rows(
            db, written, key_share_ids={parent_check_id} if attaching else ()
        )
        if rows is None:
            raise CheckBusyException()
        held = dict(rows)
        parent = held.pop(parent_check_id, None)
        if parent is None and not attaching:
            parent = await CheckCRUD.get_as_stored(db, parent_check_id)
        if parent is None:
            raise ValidationException(f"Parent check {parent_check_id} not found")
        if parent.check_type == CheckType.HEARTBEAT:
            raise ValidationException(_NEVER_A_PARENT)

        if any(c.agent_id not in guarded for c in held.values()):
            # A child moved to another agent while the guards were taken.
            raise CheckBusyException()
        by_id = {
            **{
                c.id: c
                for c in await CheckCRUD.get_as_stored_by_ids(db, desired & listed)
            },
            **held,
        }
        missing = desired - by_id.keys()
        if missing:
            raise ValidationException(f"Check {next(iter(missing))} not found")
        if any(by_id[cid].check_type == CheckType.HEARTBEAT for cid in desired):
            raise ValidationException(_SET_ON_ITSELF)
        current = {
            cid for cid, c in by_id.items() if c.depends_on_check_id == parent_check_id
        }
        to_add = desired - current
        to_remove = current - desired
        if (to_add | to_remove) - held.keys():
            # A child read as kept was detached or re-pointed meanwhile:
            # writing it would need the row (and the parent) this did not hold.
            raise CheckBusyException()

        # Attaching or detaching a synthetic check writes its dependency, a
        # change to a synthetic check, which is an admin's alone.
        touched = [by_id[cid] for cid in to_add | to_remove]
        if any(c.check_type == SYNTHETIC for c in touched):
            require_admin_actor(actor_is_admin=actor_is_admin)

        if to_add:
            await CheckDependencyCoreService._require_chains(
                db, parent, [by_id[cid] for cid in to_add], to_remove
            )

        await CheckCRUD.set_parent(
            db,
            parent_check_id,
            attach=[by_id[cid] for cid in to_add],
            detach=[by_id[cid] for cid in to_remove],
        )
        logger.info(
            "Bulk updated check dependents",
            extra={
                "parent_check_id": str(parent_check_id),
                "added": len(to_add),
                "removed": len(to_remove),
            },
        )
        return len(to_add), len(to_remove)

    @staticmethod
    @spanned()
    async def _require_chains(
        db: AsyncSession,
        parent: Check,
        children: Collection[Check],
        detached: Collection[UUID],
    ) -> None:
        """Refuse to hang `children` under `parent`, `detached` cut from it, when a
        chain would loop or grow too long; judged on the links as they would be,
        whatever the children depended on before.

        Raises:
            CheckBusyException: Another write is changing chains; nothing was changed.
            ValidationException: It names the child that does not fit.
        """
        if not await CheckDependencyCRUD.hold_dependency_chains(db):
            raise CheckBusyException()
        links = await CheckDependencyCRUD.links(db)
        for child_id in [*detached, *(child.id for child in children)]:
            links.cut(child_id)
        for child in children:
            refused = links.refusal(child.id, parent.id)
            if refused:
                raise ValidationException(
                    f"'{child.display_name}' cannot depend on "
                    f"'{parent.display_name}': {refused}"
                )
            links.link(child.id, parent.id)

    @staticmethod
    @spanned()
    async def where_dependents_go(
        db: AsyncSession, deleted: Collection[UUID]
    ) -> dict[UUID, UUID | None]:
        """Each check that depends on one of `deleted`, and where their delete moves
        it, read unheld."""
        return (await CheckDependencyCRUD.links(db)).moved_up(deleted)

    @staticmethod
    @spanned()
    async def hold(
        db: AsyncSession, check_ids: Collection[UUID], *, in_bulk_write: bool = False
    ) -> None:
        """`CheckDependencyCRUD.hold_dependency`, for a write that is refused without it.

        Raises:
            CheckBusyException: Another write holds one past a request's wait.
        """
        if not await CheckDependencyCRUD.hold_dependency(
            db, check_ids, in_bulk_write=in_bulk_write
        ):
            raise CheckBusyException()

    @staticmethod
    @spanned()
    async def hold_chained(
        db: AsyncSession, check_ids: Collection[UUID], *, in_bulk_write: bool = False
    ) -> None:
        """Take the dependency lock on each of `check_ids` that is in a chain: a write
        of many checks takes it before their rows, which it holds in id order. A
        single delete holds its check and then the checks that depend on it, whatever
        their ids, under the same lock on them all, so the two never cross.

        Raises:
            CheckBusyException: Another write holds one past a request's wait.
        """
        links = await CheckDependencyCRUD.links(db)
        await CheckDependencyCoreService.hold(
            db, links.linked(check_ids), in_bulk_write=in_bulk_write
        )

    @staticmethod
    @spanned()
    async def hold_for_change(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> Sequence[Check]:
        """The checks a write of many is about to change, as stored now, their rows
        held in id order under `hold_chained`'s locks.

        Raises:
            CheckBusyException: See `hold_chained`.
        """
        await CheckDependencyCoreService.hold_chained(db, check_ids)
        return await CheckCRUD.get_locked_by_ids(db, check_ids)

    @staticmethod
    @spanned()
    async def hold_for_long_change(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> Sequence[Check]:
        """`hold_for_change` for a write that goes on for long: it gives the
        dependency locks back once it holds every row. It waits for no check from
        there, so a delete that waits for one of them crosses with nothing, and
        another check may be pointed at one of them meanwhile.

        Raises:
            CheckBusyException: See `hold_chained`.
        """
        linked = (await CheckDependencyCRUD.links(db)).linked(check_ids)
        async with CheckDependencyCRUD.dependency_held_for(db, linked):
            return await CheckCRUD.get_locked_by_ids(db, check_ids)

    @staticmethod
    @spanned()
    async def where_agents_go(
        db: AsyncSession, deleted: Collection[UUID]
    ) -> dict[UUID, UUID | None]:
        """Each agent that depends on one of `deleted`, and the check their delete
        leaves it depending on, read unheld."""
        parents = await AgentCRUD.parents_among(db, deleted)
        if not parents:
            return {}
        links = await CheckDependencyCRUD.links(db)
        return links.agents_moved_up(parents, set(deleted))

    @staticmethod
    @spanned()
    async def where_all_go(
        db: AsyncSession, deleted: Collection[UUID]
    ) -> tuple[dict[UUID, UUID | None], set[UUID]]:
        """`where_dependents_go`, and every check that a dependent, or an agent, of
        `deleted` moves to."""
        up = await CheckDependencyCoreService.where_dependents_go(db, deleted)
        agents = await CheckDependencyCoreService.where_agents_go(db, deleted)
        to = {*up.values(), *agents.values()}
        return up, {parent for parent in to if parent is not None}

    @staticmethod
    @spanned()
    async def hold_where_dependents_go(
        db: AsyncSession, deleted: Collection[UUID]
    ) -> set[UUID]:
        """Hold, FOR KEY SHARE, the checks that a delete of `deleted` moves its
        dependents (`move_dependents_up`) and the agents that depend on one of them
        (`move_agents_up`) to; returns them. It comes before the delete holds any row: a
        delete holds what is above a check before the check, so two that meet in one
        chain wait for each other in one direction.

        One that removes checks both above and below another's cannot keep that
        direction, as it holds its rows in id order. So the dependency lock is taken
        first on each of `deleted` that is in a chain, and by a single delete on its
        check's dependents too: the two run one after the other. The caller holds
        `CheckCRUD.hold_bulk_check_writes`.

        Raises:
            CheckBusyException: Another write holds one past a request's wait.
        """
        await CheckDependencyCoreService.hold_chained(db, deleted, in_bulk_write=True)
        # Read again: a delete that was waited for moved the dependents of its own.
        _, kept = await CheckDependencyCoreService.where_all_go(db, deleted)
        if kept and await CheckCRUD.hold_rows(db, (), key_share_ids=kept) is None:
            raise CheckBusyException()
        return kept

    @staticmethod
    @spanned()
    async def move_dependents_up(
        db: AsyncSession, deleted: Collection[UUID], held: Collection[UUID]
    ) -> int:
        """Have each check that depends on one of `deleted`, whose rows are held for
        their delete, depend on the nearest check above it that stays; how many moved.
        One with none above it is left to the foreign key, which clears its parent. The
        agents that depend on one are moved apart (`move_agents_up`).

        A chain only loses checks by it, so it is judged by nobody and needs no chain
        lock: whatever another write adds meanwhile was judged on the longer chain.
        It is no change of the dependent's own, a synthetic one's included: it says
        only when its notifications are held.

        `held` is what `hold_where_dependents_go` returned, and any other check of
        the delete's that no other delete can remove meanwhile.

        Raises:
            CheckBusyException: The chain changed since, or another write holds a
                dependent past a request's wait; nothing is to be deleted.
        """
        dependents = await CheckCRUD.hold_dependents_of(db, deleted)
        if dependents is None:
            raise CheckBusyException()
        # Read once every row a link of these chains is written on is held.
        up = (await CheckDependencyCRUD.links(db)).moved_up(deleted)
        parents = {child: parent for child, parent in up.items() if parent is not None}
        if not parents.keys() <= dependents.keys() or not (
            set(parents.values()) <= set(held)
        ):
            raise CheckBusyException()
        await CheckDependencyCRUD.move(db, parents)
        if parents:
            logger.info(
                "Moved the dependents of deleted checks up",
                extra={"moved": len(parents), "to": len(set(parents.values()))},
            )
        return len(parents)

    @staticmethod
    @spanned()
    async def move_agents_up(
        db: AsyncSession,
        deleted: Collection[UUID],
        held: Collection[UUID],
        *,
        leaving: Collection[UUID] = (),
        locked: Collection[UUID] = (),
    ) -> None:
        """Have each agent that depends on one of `deleted`, whose rows `db` holds for
        their delete, depend on the nearest check above it that stays, or on none: the
        last thing before the delete itself.

        A delete goes through every result of its checks, which can take minutes, and an
        agent cannot heartbeat while another transaction holds its row. So they are moved
        in a session of its own, committed at once, and the foreign key finds none left
        to clear: none can come to depend on a check whose row is held. When the delete
        then fails they stay moved, each under a check that is there, and the same delete
        sent again goes on from that. One that is to change nothing stops before this.

        `held` is as `move_dependents_up` takes it. `leaving` are the agents the delete
        removes too, left to it, and `locked` those whose rows `db` holds, moved in it.

        Raises:
            CheckBusyException: See `move_dependents_up`.
        """
        moving = (await AgentCRUD.parents_among(db, deleted)).keys() - set(leaving)
        if own := moving & set(locked):
            await CheckDependencyCoreService._move_agents(db, deleted, held, own)
        if others := moving - set(locked):
            async with session_held_to(conditions_of(db)) as beside:
                await CheckDependencyCoreService._move_agents(
                    beside, deleted, held, others
                )

    @staticmethod
    @spanned()
    async def move_agents_with(
        db: AsyncSession,
        deleted: Collection[UUID],
        held: Collection[UUID],
        *,
        stamped: UUID,
    ) -> None:
        """`move_agents_up` for the delete a request makes, in its own transaction: a
        request holds one connection, and its statement timeout bounds how long an agent
        waits to heartbeat. `stamped` is the agent the delete writes besides: held with
        them, in id order, so that two deletes whose agents depend on each other's checks
        never cross.

        Raises:
            CheckBusyException: See `move_dependents_up`.
        """
        moving = (await AgentCRUD.parents_among(db, deleted)).keys()
        if moving:
            await CheckDependencyCoreService._move_agents(
                db, deleted, held, moving, also=[stamped]
            )

    @staticmethod
    @spanned()
    async def _move_agents(
        db: AsyncSession,
        deleted: Collection[UUID],
        held: Collection[UUID],
        agent_ids: Collection[UUID],
        also: Collection[UUID] = (),
    ) -> None:
        depend = await AgentCRUD.hold_parents_among(db, deleted, agent_ids, also)
        if depend is None:
            raise CheckBusyException()
        links = await CheckDependencyCRUD.links(db)
        to = links.agents_moved_up(depend, set(deleted))
        if not {parent for parent in to.values() if parent} <= set(held):
            raise CheckBusyException()
        await AgentCRUD.move_parents(db, to)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def lock_agents_checks(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[set[UUID], set[UUID]]:
        """Hold every check of an agent about to be deleted, and move the checks of
        other agents that depend on them up. Its checks are locked in id order, as a
        report locks them: the cascade removes them in the ORM's dependency order.
        Returns them, and the checks held to move what depends on them to.

        Raises:
            CheckBusyException: See `move_dependents_up`.
        """
        moves_to = await CheckDependencyCoreService.hold_where_dependents_go(
            db, await CheckCRUD.ids_of_agents(db, [agent_id])
        )
        await CheckCRUD.lock_for_delete(db, agent_id=agent_id)
        deleted = await CheckCRUD.ids_of_agents(db, [agent_id])
        await CheckDependencyCoreService.move_dependents_up(db, deleted, moves_to)
        return deleted, moves_to

    @staticmethod
    @spanned()
    async def counted_by_delete(
        db: AsyncSession, check_ids: Collection[UUID], *, actor_is_admin: bool
    ) -> tuple[int, int]:
        """How many of `check_ids` a bulk delete removes, and how many it leaves
        alone: the synthetic ones, for anyone but an admin. One that is gone
        already is neither."""
        there = len(await CheckDependencyCRUD.names_of(db, check_ids))
        spared = (
            0
            if actor_is_admin
            else len(await CheckDependencyCRUD.synthetic_among(db, check_ids))
        )
        return there - spared, spared

    @staticmethod
    @spanned(ids=("agent_id",))
    async def told_delete(
        db: AsyncSession,
        *,
        check_ids: Collection[UUID] = (),
        agent_id: UUID | None = None,
        actor_is_admin: bool,
    ) -> str | None:
        """What a delete of `check_ids`, or of an agent's checks, does to the checks and
        the agents that depend on them, for its confirmation; None when none does.
        Synthetic checks only an admin's delete removes are left out for anyone else."""
        deleted = (
            await CheckCRUD.ids_of_agents(db, [agent_id])
            if agent_id is not None
            else set(check_ids)
        )
        if not actor_is_admin:
            deleted -= await CheckDependencyCRUD.synthetic_among(db, deleted)
        checks = Counter(
            (await CheckDependencyCRUD.links(db)).moved_up(deleted).values()
        )
        agents = await CheckDependencyCoreService.where_agents_go(db, deleted)
        of_agents = Counter(
            parent for each, parent in agents.items() if each != agent_id
        )
        names = await CheckDependencyCoreService.names_of(db, {*checks, *of_agents})
        said = [
            told_moves(
                [
                    (names.get(parent) if parent is not None else None, count)
                    for parent, count in counts.items()
                ],
                who,
            )
            for counts, who in ((checks, "Dependents"), (of_agents, "Agents"))
        ]
        return " ".join(filter(None, said)) or None

    @staticmethod
    @spanned(ids=("check_id",))
    async def ancestors(db: AsyncSession, check_id: UUID) -> list[Check]:
        """What the check depends on, nearest first: its parent, that one's parent
        and so on, whatever state each is in."""
        return await CheckDependencyCRUD.ancestors(db, check_id)

    @staticmethod
    @spanned()
    async def descendant_ids(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Every check that depends on one of `check_ids`, at any distance."""
        return await CheckDependencyCRUD.descendant_ids(db, check_ids)

    @staticmethod
    @spanned()
    async def list_dependents(db: AsyncSession, parent_check_id: UUID) -> list[Check]:
        """Checks that depend on the given parent itself, not on one below it.

        The predicate is a plain column equality, so the query does it rather
        than loading every check and filtering in Python.
        """
        return list(await CheckCRUD.list_dependents(db, parent_check_id))

    @staticmethod
    @spanned()
    async def list_potential_dependents(
        db: AsyncSession, parent_check_id: UUID
    ) -> list[Check]:
        """Checks that *could* become children of this parent: all but itself, what
        it depends on, heartbeats, and those whose own chain does not fit under it.
        One that depends on it already is always among them."""
        links = await CheckDependencyCRUD.links(db)
        return [
            check
            for check in await CheckDependencyCRUD.list_linkable(db)
            if check.depends_on_check_id == parent_check_id
            or links.refusal(check.id, parent_check_id) is None
        ]

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_dependency_info(db: AsyncSession, check_id: UUID) -> DependencyInfo:
        """Where the check stands in its chain, for its page."""
        above = await CheckDependencyCRUD.ancestors(db, check_id)
        ids = [check.id for check in above]
        # A disabled one has no current result: it mutes nobody.
        current = (
            await CheckResultCRUD.get_current_results_batch(
                db, ids, placement=await AgentAssignmentCoreService.placement(db, ids)
            )
            if ids
            else {}
        )
        return DependencyInfo(
            ancestors=[
                (check, current[check.id].success if check.id in current else None)
                for check in above
            ],
            dependent_count=await CheckCRUD.count_dependents(db, check_id),
            descendant_count=len(
                await CheckDependencyCRUD.descendant_ids(db, [check_id])
            ),
        )

    @staticmethod
    @spanned()
    async def names_of(
        db: AsyncSession, check_ids: Collection[UUID | None]
    ) -> dict[UUID, str]:
        """The names of `check_ids`, by id."""
        return await CheckDependencyCRUD.names_of(
            db, {check_id for check_id in check_ids if check_id is not None}
        )

    @staticmethod
    @spanned()
    async def list_eligible_parents(
        db: AsyncSession, exclude_check_id: UUID | None = None
    ) -> list[Check]:
        """Checks that may be selected as the parent of `exclude_check_id`, or of a
        new check: all but itself, what depends on it, heartbeats, and those too far
        down a chain. The parent it has is always among them."""
        links = await CheckDependencyCRUD.links(db)
        own = exclude_check_id
        height = links.height(own) if own is not None else 1
        return [
            check
            for check in await CheckDependencyCRUD.list_linkable(db)
            if (own is not None and links.parent(own) == check.id)
            or chain_refusal(own, [check.id, *links.ancestors(check.id)], height)
            is None
        ]

    @staticmethod
    @spanned()
    async def link(db: AsyncSession, check: Check, parent_id: UUID) -> None:
        """Have `check`, whose row this transaction has written or holds, depend on
        `parent_id`, held FOR KEY SHARE. It takes the chain lock, so it is the last
        thing the write waits for.

        Raises:
            CheckBusyException: Another write is changing chains.
            ValidationException: It says why the check may not. The caller's
                transaction is to be rolled back: the rest of the write is in it.
        """
        if not await CheckDependencyCRUD.hold_dependency_chains(db):
            raise CheckBusyException()
        # As committed now: a link committed while this write waited is seen.
        parent = await CheckCRUD.get_as_stored(db, parent_id)
        if parent is None:
            raise ValidationException(f"Parent check {parent_id} not found")
        if parent.check_type == CheckType.HEARTBEAT:
            raise ValidationException(_NEVER_A_PARENT)

        refused = chain_refusal(
            check.id,
            [parent_id, *await CheckDependencyCRUD.ancestor_ids(db, parent_id)],
            await CheckDependencyCRUD.height(db, check.id),
        )
        if refused:
            raise ValidationException(refused)
        check.depends_on_check_id = parent_id
        await CheckCRUD.save_check(db, check)

    @staticmethod
    @spanned()
    async def list_eligible_parent_rows(
        db: AsyncSession, exclude_check_id: UUID | None = None
    ) -> dict[str, list[CheckInDB]]:
        """Eligible parent checks, grouped by agent name.

        Grouped HERE because the agent name comes from `check.agent`, a
        relationship: the rows are eager-loaded inside this session, and a
        schema that carried the relationship would lazy-load it outside one.
        """
        return CheckDependencyCoreService._by_agent(
            await CheckDependencyCoreService.list_eligible_parents(
                db, exclude_check_id=exclude_check_id
            )
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def list_agent_parent_rows(
        db: AsyncSession, agent_id: UUID, parent_id: UUID | None
    ) -> dict[str, list[CheckInDB]]:
        """The checks an agent may depend on, grouped by agent name: all but
        heartbeats and those it alone runs; the one it has is always among them."""
        return CheckDependencyCoreService._by_agent(
            [
                check
                for check in await CheckDependencyCRUD.list_linkable(db)
                if check.id == parent_id
                or check.agent_id != agent_id
                or check.assignment_mode != AssignmentMode.MANUAL
            ]
        )

    @staticmethod
    def _by_agent(checks: Iterable[Check]) -> dict[str, list[CheckInDB]]:
        grouped: dict[str, list[CheckInDB]] = {}
        for c in checks:
            agent_name = (
                c.agent.agent_name if c.agent and c.agent.agent_name else "unknown"
            )
            grouped.setdefault(agent_name, []).append(CheckInDB.model_validate(c))
        return grouped
