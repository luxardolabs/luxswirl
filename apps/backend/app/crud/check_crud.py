"""
Check CRUD - database queries for check operations.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    Row,
    Select,
    String,
    Text,
    Uuid,
    and_,
    any_,
    case,
    cast,
    delete,
    func,
    inspect,
    literal,
    null,
    or_,
    select,
    text,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
from sqlalchemy.orm import selectinload, undefer
from sqlalchemy.sql import ColumnElement

from app.core.agent_features import needed_features
from app.core.check_placement import Placement
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentBusyException,
    CheckBusyException,
    CheckNameTakenException,
)
from app.crud._check_health import current_result, health_condition
from app.crud._check_search import ids_matching_search
from app.crud._request_wait import refused_past_request_wait, within_request_wait
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import (
    FEATURED_CHECK_TYPES,
    AssignmentMode,
    CheckHealthStatus,
    CheckType,
)
from app.models.heartbeat_model import Heartbeat


@dataclass(frozen=True, slots=True)
class PlacedCheck:
    """What says which agents run a check placed by a selector."""

    id: UUID
    assignment_mode: str
    agent_selector: dict[str, Any] | None
    needed_features: frozenset[str] = frozenset()


# The first key of the two-key advisory lock that keeps the writers choosing
# an agent's check names to one transaction at a time (the second is the agent
# id's hashtext). Any constant works: the two-key space does not overlap the
# one-key space other advisory locks use.
_CHECK_NAMES_LOCK_CLASS = 1_826_301_559
# The first key of the synthetic guard (`hold_synthetic_guard`), likewise.
_SYNTHETIC_GUARD_LOCK_CLASS = 1_826_301_560
# The first key of the dependency lock (`hold_dependency`), likewise.
_CHECK_DEPENDENCY_LOCK_CLASS = 1_826_301_561
# The placement lock (`hold_placement`): one lock for the whole server, its
# two keys this class and 0.
_SYNTHETIC_PLACEMENT_LOCK_CLASS = 1_826_301_562
_SYNTHETIC_PLACEMENT_KEY = 0
# The bulk check writes lock (`hold_bulk_check_writes`): one lock for the whole
# server, its two keys this class and 0.
_BULK_CHECK_WRITES_LOCK_CLASS = 1_826_301_563
_BULK_CHECK_WRITES_KEY = 0
# The chain lock (`hold_dependency_chains`): one lock for the whole server, its
# two keys this class and 0.
_DEPENDENCY_CHAINS_LOCK_CLASS = 1_826_301_572
_DEPENDENCY_CHAINS_KEY = 0


NAME_CONSTRAINT = "uq_checks_agent_id_display_name"


def raise_if_name_taken(error: IntegrityError, display_name: str) -> None:
    """Raise CheckNameTakenException when `error` is the agent's one-name
    unique index refusing `display_name`; return for any other refusal."""
    if NAME_CONSTRAINT in str(error.orig):
        raise CheckNameTakenException(display_name) from error


class SeriesName(NamedTuple):
    """What a check's metrics series are labelled with."""

    check_id: UUID
    name: str
    type: str
    # The one agent that runs it: a manual check's own, None for a placed one.
    only_agent_id: UUID | None
    # An enabled heartbeat's last result, and the name of the row that owns it.
    owner: str | None = None
    last_success: bool | None = None
    last_result_at: datetime | None = None
    # Whether a latency degrades it.
    has_limit: bool = False


class CheckCRUD:
    """Database queries for checks."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_check(db: AsyncSession, check: Check) -> Check:
        """Insert a check inside a savepoint, so a name its agent's other check
        took meanwhile refuses only this insert; the refreshed row with its agent
        loaded.

        Raises:
            CheckNameTakenException: The agent has a check of this name.
        """
        # Read before the flush: a refused flush expires the row.
        display_name = check.display_name
        try:
            async with db.begin_nested():
                db.add(check)
                await db.flush()
        except IntegrityError as e:
            raise_if_name_taken(e, display_name)
            raise
        await db.refresh(check, ["agent"])
        return check

    @staticmethod
    async def save_check(db: AsyncSession, check: Check) -> Check:
        """Write a check's changed fields; the row with what the database set
        reloaded and its agent still loaded.

        Only the attributes the flush expired (the server-set `updated_at`) are
        reloaded. Refreshing the whole row, or its `agent`, leaves `agent`
        unloaded whenever the agent's `checks` are loaded in the session, and
        the next read of it would be a lazy load, which async cannot do.
        """
        # Read before the flush: a refused flush expires the row.
        display_name = check.display_name
        try:
            await db.flush()
        except IntegrityError as e:
            raise_if_name_taken(e, display_name)
            raise
        expired = inspect(check).expired_attributes
        if expired:
            await db.refresh(check, list(expired))
        return check

    @staticmethod
    async def set_parent(
        db: AsyncSession,
        parent_check_id: UUID,
        attach: Sequence[Check],
        detach: Sequence[Check],
    ) -> None:
        """Point ``attach`` at the parent and clear ``detach``'s parent."""
        for check in attach:
            check.depends_on_check_id = parent_check_id
        for check in detach:
            check.depends_on_check_id = None
        await db.flush()

    @staticmethod
    async def set_parents(
        db: AsyncSession, parents: Mapping[UUID, UUID | None]
    ) -> None:
        """Have each check depend on what `parents` gives it, or on nothing, in one
        flush. The transaction holds their rows, and has judged the links."""
        for check in await CheckCRUD.get_as_stored_by_ids(db, parents.keys()):
            check.depends_on_check_id = parents[check.id]
        await db.flush()

    @staticmethod
    async def load_agent(db: AsyncSession, check: Check) -> None:
        await db.refresh(check, ["agent"])

    @staticmethod
    async def key_share_existing(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> set[UUID]:
        """Those of `check_ids` whose check still exists, each locked FOR KEY SHARE
        to the transaction's end.

        It is the lock an insert of a row referencing the check takes: a delete of
        one of them waits for this transaction, and a check deleted before this
        read is left out, so its results are not inserted against a missing row.
        The rows are locked in id order, the order an agent delete removes its
        checks in, so the two never wait on each other in a cycle. Stated limit: a
        check whose every result turns out a duplicate (skipped by the insert)
        stays locked to the transaction's end too.
        """
        if not check_ids:
            return set()
        rows = await db.scalars(
            select(Check.id)
            .where(Check.id.in_(set(check_ids)))
            .order_by(Check.id)
            .with_for_update(read=True, key_share=True)
        )
        return set(rows)

    @staticmethod
    async def hold_existing(db: AsyncSession, check_ids: Sequence[UUID]) -> set[UUID]:
        """`key_share_existing` for a write a request may make: it waits for a delete
        of one of them at most part of its statement timeout.

        Raises:
            CheckBusyException: That wait ran out; none is held.
        """

        async def take() -> set[UUID]:
            return await CheckCRUD.key_share_existing(db, check_ids)

        held = await within_request_wait(db, take)
        if held is None:
            raise CheckBusyException()
        return held

    @staticmethod
    async def hold_reported(db: AsyncSession, check_ids: Sequence[UUID]) -> set[UUID]:
        """`key_share_existing` for an agent's report, which waits for a delete of one
        of them at most part of its statement timeout.

        Raises:
            AgentBusyException: That wait ran out; the transaction is over.
        """
        if not check_ids:
            return set()
        async with refused_past_request_wait(db, AgentBusyException):
            return await CheckCRUD.key_share_existing(db, check_ids)

    @staticmethod
    async def lock_for_delete(
        db: AsyncSession,
        *,
        check_ids: Sequence[UUID] | None = None,
        agent_id: UUID | None = None,
    ) -> None:
        """Lock the checks a delete is about to remove (`check_ids`, or every check
        of `agent_id`) FOR UPDATE, in id order, before it removes any.

        A report locks the checks its results reference in the same order, so
        the two never wait on each other in a cycle, whatever order the delete
        then removes the rows in (the ORM removes a dependent check before its
        parent).
        """
        condition = (
            Check.agent_id == agent_id
            if agent_id is not None
            else Check.id.in_(set(check_ids or ()))
        )
        await CheckCRUD._lock_in_id_order(db, condition, key_share=False)

    @staticmethod
    async def _lock_in_id_order(
        db: AsyncSession, condition: ColumnElement[bool], *, key_share: bool
    ) -> None:
        """Lock the checks `condition` selects in id order: FOR UPDATE, or FOR NO
        KEY UPDATE with `key_share` (a write that changes no key, which a report's
        KEY SHARE lock does not wait for). Every writer of many checks locks them
        this way first, so no two wait on each other in a cycle."""
        await db.execute(
            select(Check.id)
            .where(condition)
            .order_by(Check.id)
            .with_for_update(key_share=key_share)
        )

    @staticmethod
    async def _advisory_locks(
        db: AsyncSession, lock_class: int, keys: Collection[UUID]
    ) -> bool:
        """Take `lock_class`'s transaction advisory lock on each of `keys`
        in id order, waiting as `within_request_wait` does; False when the
        wait ran out (none is then held). One statement, however many: `unnest`
        gives its rows in the array's order, and each lock is taken as its row
        is read."""
        ordered = [str(key) for key in sorted(set(keys))]
        if not ordered:
            return True

        async def take() -> bool:
            each = func.unnest(cast(ordered, ARRAY(Text))).column_valued("key")
            await db.execute(
                select(func.pg_advisory_xact_lock(lock_class, func.hashtext(each)))
            )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    async def hold_synthetic_guard(
        db: AsyncSession, agent_ids: Collection[UUID]
    ) -> bool:
        """Take the transaction's synthetic guard on each of `agent_ids`, in id
        order: an advisory lock per agent that every write making one of the
        agent's checks synthetic, and every non-admin write judged on whether
        one is, holds to its transaction's end. A judgement made under it reads
        the agent's checks as committed with no such write in flight. Reports
        and other row writers take no advisory lock and are never held by it.
        A request waits for it at most part of its statement timeout (a long
        job holding it, such as an import with a synthetic entry, refuses the
        request); False when that wait ran out."""
        return await CheckCRUD._advisory_locks(
            db, _SYNTHETIC_GUARD_LOCK_CLASS, agent_ids
        )

    @staticmethod
    async def hold_placement(db: AsyncSession) -> bool:
        """Take the transaction's synthetic placement lock: one lock for the
        server, before any other a write takes (the names hold, the synthetic
        guards, the dependency lock, rows). Every write that creates, changes
        or deletes a synthetic check placed by selector (replicate or
        distribute, which reaches every agent its selector matches, whoever
        owns it), and every non-admin agent rename, retag or approval, which
        judges the synthetic checks the agent is placed to run, holds it to
        its transaction's end, so that judgement reads them as committed with
        no such write in flight. Taking it again in the same transaction waits
        for nothing. A request waits for it at most part of its statement
        timeout; False when that wait ran out."""

        async def take() -> bool:
            await db.execute(
                select(
                    func.pg_advisory_xact_lock(
                        _SYNTHETIC_PLACEMENT_LOCK_CLASS, _SYNTHETIC_PLACEMENT_KEY
                    )
                )
            )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    async def hold_bulk_check_writes(db: AsyncSession) -> bool:
        """Take the transaction's bulk check writes lock: one lock for the
        server, held by every maintenance job that writes many checks across
        agents (an agent delete by hand, by job or by the stale cleanup, a bulk
        delete of checks, an import), after the placement lock and before any
        other, so they run one at a time. Each removes or links checks whose
        dependents or parents can sit on another agent, so two at once would
        each hold their own rows and wait for the other's. A request waits for
        it at most part of its
        statement timeout; False when that wait ran out."""

        async def take() -> bool:
            await db.execute(
                select(
                    func.pg_advisory_xact_lock(
                        _BULK_CHECK_WRITES_LOCK_CLASS, _BULK_CHECK_WRITES_KEY
                    )
                )
            )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    async def hold_agent_for_placement(
        db: AsyncSession, agent_id: UUID, *, for_update: bool = False
    ) -> bool:
        """Hold `agent_id`'s row FOR NO KEY UPDATE (FOR UPDATE with
        `for_update`, what an approval takes) to the transaction's end and
        reload it as stored now, for a placement judgement of the agent made
        under the placement lock: a write of the row in flight (an admin's
        edit, an approval, a heartbeat) is waited for and seen, while a FOR
        KEY SHARE holder (a writer of the agent's checks, for its whole run)
        neither holds FOR NO KEY UPDATE up nor is held by it. A request waits
        for it at most part of its statement timeout, so the placement lock is
        never held longer for it; False when that wait ran out."""

        async def take() -> bool:
            await db.execute(
                select(Agent)
                .where(Agent.id == agent_id)
                # key_share on a write lock is PostgreSQL's FOR NO KEY UPDATE.
                .with_for_update(key_share=not for_update)
                .execution_options(populate_existing=True)
            )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    async def any_by_selector_named(
        db: AsyncSession, agent_id: UUID, names: Collection[str]
    ) -> bool:
        """Whether any of `agent_id`'s own checks named one of `names` is placed
        by selector (replicate or distribute), of any type, read unheld."""
        if not names:
            return False
        found = await db.scalar(
            select(Check.id)
            .where(
                Check.agent_id == agent_id,
                Check.display_name.in_(set(names)),
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
            .limit(1)
        )
        return found is not None

    @staticmethod
    async def holds_placement(db: AsyncSession) -> bool:
        """Whether this transaction holds the synthetic placement lock."""
        held = await db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
                " AND granted AND pid = pg_backend_pid() AND objsubid = 2"
                " AND classid::bigint = :lock_class AND objid::bigint = :key)"
            ).bindparams(
                lock_class=_SYNTHETIC_PLACEMENT_LOCK_CLASS,
                key=_SYNTHETIC_PLACEMENT_KEY,
            )
        )
        return bool(held)

    @staticmethod
    async def any_placed_by_selector(
        db: AsyncSession,
        *,
        check_ids: Collection[UUID] = (),
        agent_id: UUID | None = None,
    ) -> bool:
        """Whether any of `check_ids`, or of `agent_id`'s own checks, is a
        synthetic check placed by selector, as committed now, read unheld."""
        owned: list[ColumnElement[bool]] = []
        if check_ids:
            owned.append(Check.id.in_(set(check_ids)))
        if agent_id is not None:
            owned.append(Check.agent_id == agent_id)
        if not owned:
            return False
        found = await db.scalar(
            select(Check.id)
            .where(
                or_(*owned),
                Check.check_type == CheckType.SYNTHETIC,
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
            .limit(1)
        )
        return found is not None

    @staticmethod
    async def placed_by_selector_ids(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Which of `check_ids` are synthetic checks placed by selector, as
        committed now (what a write that holds their rows judges again)."""
        if not check_ids:
            return set()
        rows = await db.scalars(
            select(Check.id).where(
                Check.id.in_(set(check_ids)),
                Check.check_type == CheckType.SYNTHETIC,
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
        )
        return set(rows)

    @staticmethod
    async def list_placed_of_agents(
        db: AsyncSession, agent_ids: Collection[UUID]
    ) -> list[tuple[UUID, dict[str, Any] | None]]:
        """The owner and selector of each replicate or distribute check the agents
        own."""
        # unbounded-reads: whether deleting an agent takes a check from others is judged over all its placed checks
        rows = await db.execute(
            select(Check.agent_id, Check.agent_selector).where(
                Check.agent_id.in_(set(agent_ids)),
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
        )
        return [(agent_id, selector) for agent_id, selector in rows]

    @staticmethod
    async def hold_dependency(db: AsyncSession, check_ids: Collection[UUID]) -> bool:
        """Take the transaction's dependency lock on each of `check_ids`, in id
        order: every write that makes a check depend on a parent holds it on
        both, and every delete of a check on that check, before any row, so
        neither waits for a row while the other waits for its own. Whether the
        link makes a valid chain is judged under `hold_dependency_chains`. A
        request waits for it at most part of its statement timeout; False when
        that wait ran out."""
        return await CheckCRUD._advisory_locks(
            db, _CHECK_DEPENDENCY_LOCK_CLASS, check_ids
        )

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

    @staticmethod
    async def hold_rows(
        db: AsyncSession,
        check_ids: Collection[UUID],
        *,
        for_delete: bool = False,
        key_share_ids: Collection[UUID] = (),
    ) -> dict[UUID, Check] | None:
        """The checks as stored now, with agent loaded, each row held to the
        transaction's end with the lock its write needs: FOR UPDATE for a
        delete, else FOR NO KEY UPDATE; `key_share_ids` (a parent a write
        points a check at) FOR KEY SHARE, what that foreign key reads, so a
        write of the parent never holds it up while a delete of it does. The
        parents are held first, then the rows written, each in id order. A
        request waits for them at most part of its statement timeout; None when
        that wait ran out. The session's pending changes are flushed first."""
        await db.flush()
        written = set(check_ids)
        shared = set(key_share_ids) - written

        async def take() -> dict[UUID, Check]:
            held: dict[UUID, Check] = {}
            # The parents first, then the rows written, each in id order: a
            # delete holds the checks it removes, then the dependents whose
            # parent it clears; a write holding its row while it waited for
            # the parent it points at would cross it.
            for check_id in [*sorted(shared), *sorted(written)]:
                query = (
                    select(Check)
                    .where(Check.id == check_id)
                    .options(selectinload(Check.agent))
                    .execution_options(populate_existing=True)
                )
                if check_id in shared:
                    query = query.with_for_update(read=True, key_share=True)
                else:
                    query = query.with_for_update(key_share=not for_delete)
                check = (await db.execute(query)).scalar_one_or_none()
                if check is not None:
                    held[check_id] = check
            return held

        return await within_request_wait(db, take)

    @staticmethod
    async def hold_dependents_of(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, UUID | None] | None:
        """The checks that depend on one of `check_ids`, whose rows the transaction
        holds, each with that parent as stored now, held in id order FOR NO KEY
        UPDATE: an edit pointing one elsewhere is waited for and seen. A request
        waits at most part of its statement timeout; None when that wait ran out."""

        async def take() -> dict[UUID, UUID | None]:
            # unbounded-reads: a delete moves every check that depends on what it removes
            rows = await db.execute(
                select(Check.id, Check.depends_on_check_id)
                .where(
                    Check.depends_on_check_id
                    == any_(literal(list(check_ids), ARRAY(Uuid)))
                )
                .order_by(Check.id)
                .with_for_update(key_share=True)
            )
            return {row.id: row.depends_on_check_id for row in rows}

        return await within_request_wait(db, take)

    @staticmethod
    async def ids_of_agents(db: AsyncSession, agent_ids: Collection[UUID]) -> set[UUID]:
        """The checks the agents own, by id."""
        # unbounded-reads: an agent's delete removes every check it owns
        rows = await db.scalars(select(Check.id).where(Check.agent_id.in_(agent_ids)))
        return set(rows)

    @staticmethod
    async def agent_ids_of(db: AsyncSession, check_ids: Collection[UUID]) -> set[UUID]:
        """The agents owning `check_ids`, as committed now, read without a lock."""
        if not check_ids:
            return set()
        rows = await db.scalars(
            select(Check.agent_id).where(Check.id.in_(set(check_ids))).distinct()
        )
        return set(rows)

    @staticmethod
    async def delete_check(db: AsyncSession, check: Check) -> None:
        """Delete the check and its alert mappings.

        The check's row is locked first: a transaction that holds it FOR SHARE
        (an alert change judging it) finishes before the mappings are deleted,
        so the two never wait on each other's rows.
        """
        await db.execute(select(Check.id).where(Check.id == check.id).with_for_update())
        await db.delete(check)
        await db.flush()

    @staticmethod
    async def exists(db: AsyncSession, check_id: UUID) -> bool:
        """Whether the check exists."""
        result = await db.execute(select(Check.id).where(Check.id == check_id))
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def get_by_id(
        db: AsyncSession, check_id: UUID, *, include_script_code: bool = False
    ) -> Check | None:
        """Get a check by id with agent loaded (optionally undeferring script_code)."""
        query = (
            select(Check).where(Check.id == check_id).options(selectinload(Check.agent))
        )
        if include_script_code:
            query = query.options(undefer(Check.script_code))
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_as_stored(
        db: AsyncSession, check_id: UUID, *, include_script_code: bool = False
    ) -> Check | None:
        """The check as committed now (the session's copy reloaded), with agent
        loaded, read without a lock. The session's pending changes are flushed
        first, so reloading the row keeps them."""
        await db.flush()
        query = (
            select(Check)
            .where(Check.id == check_id)
            .options(selectinload(Check.agent))
            .execution_options(populate_existing=True)
        )
        if include_script_code:
            query = query.options(undefer(Check.script_code))
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_as_stored_by_ids(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> Sequence[Check]:
        """`check_ids` as committed now (the session's copies reloaded), with
        agent loaded, read without a lock. The session's pending changes are
        flushed first, so reloading the rows keeps them."""
        if not check_ids:
            return []
        await db.flush()
        result = await db.execute(
            select(Check)
            .where(Check.id.in_(set(check_ids)))
            .options(selectinload(Check.agent))
            .execution_options(populate_existing=True)
        )
        return result.scalars().all()

    @staticmethod
    async def get_locked_by_ids(
        db: AsyncSession, check_ids: Collection[UUID], *, for_delete: bool = False
    ) -> Sequence[Check]:
        """`check_ids` as stored now, with agent loaded, their rows held in id
        order (as every writer of many checks locks them) to the transaction's
        end: FOR UPDATE for a delete, else FOR NO KEY UPDATE. The session's
        pending changes are flushed first, so reading the rows keeps them."""
        if not check_ids:
            return []
        await db.flush()
        result = await db.execute(
            select(Check)
            .where(Check.id.in_(set(check_ids)))
            .order_by(Check.id)
            .options(selectinload(Check.agent))
            .with_for_update(key_share=not for_delete)
            .execution_options(populate_existing=True)
        )
        return result.scalars().all()

    @staticmethod
    async def agent_has_synthetic(db: AsyncSession, agent_id: UUID) -> bool:
        """Whether `agent_id` owns a synthetic check, as committed now."""
        found = await db.execute(
            select(Check.id)
            .where(Check.agent_id == agent_id, Check.check_type == CheckType.SYNTHETIC)
            .limit(1)
        )
        return found.first() is not None

    @staticmethod
    async def list_paginated(
        db: AsyncSession,
        *,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        search_full_target: bool = False,
        with_heartbeats: bool = False,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[Sequence[Check], int]:
        """Paginated list of checks with agent loaded and filters applied."""
        clauses = await CheckCRUD._list_filters(
            db,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=search_full_target,
            with_heartbeats=with_heartbeats,
        )
        total = (
            await db.execute(select(func.count(Check.id)).where(*clauses))
        ).scalar_one()
        result = await db.execute(
            select(Check)
            .options(selectinload(Check.agent), undefer(Check.script_code))
            .where(*clauses)
            .order_by(Check.agent_id, Check.display_name)
            .offset(skip)
            .limit(limit)
        )
        return result.scalars().all(), total

    @staticmethod
    async def list_placed(
        db: AsyncSession, check_ids: Collection[UUID] | None = None
    ) -> list[PlacedCheck]:
        """The checks placed by a selector (each of `check_ids`, when given),
        only what says where they run."""
        query = select(Check.id, Check.assignment_mode, Check.agent_selector).where(
            Check.assignment_mode != AssignmentMode.MANUAL
        )
        if check_ids is not None:
            query = query.where(Check.id.in_(list(check_ids)))
        # unbounded-reads: which agents run a check decides its health, which a status filter asks of every check
        result = await db.execute(query)
        return [PlacedCheck(*row) for row in result.all()]

    @staticmethod
    async def list_names_and_tags(
        db: AsyncSession, *, tag: str | None = None
    ) -> list[tuple[UUID, str, list[str]]]:
        """Every check's id, name and tags (each check's that has `tag`, when given),
        heartbeats among them, disabled ones too."""
        query = select(Check.id, Check.display_name, Check.tags)
        if tag is not None:
            query = query.where(Check.tags.op("@>")(cast([tag], ARRAY(String))))
        # unbounded-reads: a report groups every check, and reads three short columns of each
        result = await db.execute(query.order_by(Check.display_name, Check.id))
        return [(check_id, name, tags or []) for check_id, name, tags in result.all()]

    @staticmethod
    async def list_enabled_selectors(db: AsyncSession) -> list[dict[str, Any] | None]:
        """The selector of each enabled replicate or distribute check."""
        # unbounded-reads: which checks a pending agent's tags select is worked out in core over every placed check
        result = await db.execute(
            select(Check.agent_selector).where(
                Check.enabled.is_(True),
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
        )
        return list(result.scalars().all())

    @staticmethod
    async def needed_features_of(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, frozenset[str]]:
        """What each of these checks needs of an agent, for those that need any
        (`app.core.agent_features`). Each config read is decrypted, so ask only when
        an agent lacks a feature."""
        result = await db.execute(
            select(
                Check.id,
                Check.check_type,
                case(
                    (Check.check_type.in_(FEATURED_CHECK_TYPES), Check.check_config),
                    else_=null(),
                ).label("check_config"),
                Check.latency_fail_ms,
            ).where(
                Check.id.in_(list(check_ids)),
                or_(
                    Check.check_type.in_(FEATURED_CHECK_TYPES),
                    Check.latency_fail_ms.is_not(None),
                ),
            )
        )
        found: dict[UUID, frozenset[str]] = {}
        for check_id, check_type, config, latency_fail_ms in result.all():
            if needed := needed_features(check_type, config, latency_fail_ms):
                found[check_id] = needed
        return found

    @staticmethod
    async def list_page_with_health(
        db: AsyncSession,
        *,
        placement: Placement,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        search_full_target: bool = False,
        status: CheckHealthStatus | None = None,
        degraded: bool = False,
        with_heartbeats: bool = False,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[list[tuple[Check, bool | None, float | None, float | None]], int]:
        """`list_paginated`'s page, each check with its current result's success,
        latency and the latency that degrades it (all None when it has none),
        filtered on that health, or to the degraded ones; `placement` is the agents
        that run each check placed by a selector.

        One statement reads both the filter and the health it serves, so a
        result landing mid-request cannot list a check under one status and
        serve it with another.
        """
        current = current_result(placement)
        clauses = await CheckCRUD._list_filters(
            db,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=search_full_target,
            with_heartbeats=with_heartbeats,
        )
        if status is not None:
            clauses.append(health_condition(current, status))
        if degraded:
            clauses.append(current.c.slow_ms.is_not(None))
        total = (
            await db.execute(
                select(func.count(Check.id)).outerjoin(current, true()).where(*clauses)
            )
        ).scalar_one()
        result = await db.execute(
            select(Check, current.c.success, current.c.latency_ms, current.c.slow_ms)
            .options(selectinload(Check.agent), undefer(Check.script_code))
            .outerjoin(current, true())
            .where(*clauses)
            .order_by(Check.agent_id, Check.display_name)
            .offset(skip)
            .limit(limit)
        )
        return [
            (check, success, latency_ms, slow_ms)
            for check, success, latency_ms, slow_ms in result.all()
        ], total

    @staticmethod
    async def count_with_tags(
        db: AsyncSession,
        *,
        placement: Placement,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        search_full_target: bool = False,
        status: CheckHealthStatus | None = None,
    ) -> tuple[int, list[tuple[str, int]]]:
        """How many checks `list_page_with_health` would list in all, and how many
        of them carry each tag, most used first."""
        found = (
            await CheckCRUD._matching(
                db,
                placement=placement,
                agent_id=agent_id,
                check_type=check_type,
                enabled_only=enabled_only,
                tag=tag,
                search=search,
                search_full_target=search_full_target,
                status=status,
            )
        ).cte("found")
        total = (await db.execute(select(func.count()).select_from(found))).scalar_one()
        carried = select(found.c.id, func.unnest(found.c.tags).label("tag")).subquery(
            "carried"
        )
        count = func.count(carried.c.id.distinct())
        tags = await db.execute(
            select(carried.c.tag, count)
            .group_by(carried.c.tag)
            .order_by(count.desc(), carried.c.tag)
        )
        return total, [(name, number) for name, number in tags.all()]

    @staticmethod
    async def matching_ids(
        db: AsyncSession,
        *,
        limit: int,
        placement: Placement,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        search_full_target: bool = False,
        status: CheckHealthStatus | None = None,
        with_heartbeats: bool = False,
    ) -> list[UUID]:
        """The id of every check `list_page_with_health` would list in all, in its
        order, at most `limit`."""
        matching = await CheckCRUD._matching(
            db,
            placement=placement,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=search_full_target,
            status=status,
            with_heartbeats=with_heartbeats,
        )
        rows = await db.execute(
            matching.order_by(Check.agent_id, Check.display_name).limit(limit)
        )
        return [check_id for check_id, _ in rows.all()]

    @staticmethod
    async def _matching(
        db: AsyncSession,
        *,
        placement: Placement,
        agent_id: UUID | None,
        check_type: str | None,
        enabled_only: bool,
        tag: str | None,
        search: str | None,
        search_full_target: bool,
        status: CheckHealthStatus | None,
        with_heartbeats: bool = False,
    ) -> Select[UUID, list[str] | None]:
        """The id and tags of every check `list_page_with_health` would list."""
        clauses = await CheckCRUD._list_filters(
            db,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=search_full_target,
            with_heartbeats=with_heartbeats,
        )
        matching = select(Check.id, Check.tags).where(*clauses)
        if status is None:
            return matching
        current = current_result(placement)
        return matching.outerjoin(current, true()).where(
            health_condition(current, status)
        )

    @staticmethod
    async def _list_filters(
        db: AsyncSession,
        *,
        agent_id: UUID | None,
        check_type: str | None,
        enabled_only: bool,
        tag: str | None,
        search: str | None,
        search_full_target: bool,
        with_heartbeats: bool = False,
    ) -> list[ColumnElement[bool]]:
        """The WHERE clauses the check lists share."""
        clauses: list[ColumnElement[bool]] = []
        if agent_id is not None:
            clauses.append(Check.agent_id == agent_id)
        # A heartbeat, which no agent runs, is listed only when it is asked for.
        if check_type:
            clauses.append(Check.check_type == check_type)
        elif not with_heartbeats:
            clauses.append(Check.check_type != CheckType.HEARTBEAT)
        if enabled_only:
            clauses.append(Check.enabled.is_(True))
        if tag:
            clauses.append(Check.tags.op("@>")(cast([tag], ARRAY(String))))
        if search:
            matching = await ids_matching_search(
                db, clauses, search, full_target=search_full_target
            )
            # One array, not one parameter an id: a statement takes 32,767.
            clauses.append(
                Check.id == any_(cast(matching, ARRAY(PG_UUID(as_uuid=True))))
            )
        return clauses

    @staticmethod
    async def list_for_agent(db: AsyncSession, agent_id: UUID) -> Sequence[Check]:
        """All checks for an agent, ordered by display_name, with agent + script_code loaded."""
        result = await db.execute(
            select(Check)
            .where(Check.agent_id == agent_id)
            .options(selectinload(Check.agent), undefer(Check.script_code))
            .order_by(Check.display_name)
        )
        return result.scalars().all()

    @staticmethod
    async def hold_names(db: AsyncSession, agent_id: UUID) -> bool:
        """Take the transaction's advisory lock on the names of `agent_id`'s
        checks: a second writer that reads them to choose new names waits for
        this transaction's end and then reads what it made. The lock excludes
        those writers alone; the agent's row stays free for its own requests.
        A request waits for it at most part of its statement timeout (an
        import holds it for its run); False when that wait ran out."""
        return await CheckCRUD._advisory_locks(db, _CHECK_NAMES_LOCK_CLASS, {agent_id})

    @staticmethod
    async def display_names_for_agent(
        db: AsyncSession, agent_id: UUID
    ) -> Sequence[str]:
        """The display name of each of an agent's checks."""
        result = await db.execute(
            select(Check.display_name).where(Check.agent_id == agent_id)
        )
        return result.scalars().all()

    @staticmethod
    def savepoint(db: AsyncSession) -> AsyncSessionTransaction:
        """A savepoint for one entry of a run: a write it refuses rolls back only
        what was written inside it, and the session stays usable."""
        return db.begin_nested()

    @staticmethod
    async def ids_by_name(db: AsyncSession, agent_id: UUID) -> dict[str, UUID]:
        """The agent's checks' ids, by name."""
        rows = await db.execute(
            select(Check.display_name, Check.id).where(Check.agent_id == agent_id)
        )
        return {row.display_name: row.id for row in rows}

    @staticmethod
    async def namesakes(
        db: AsyncSession, display_name: str, check_type: str
    ) -> Sequence[Row[tuple[UUID, UUID, str, str, str, str, dict[str, Any] | None]]]:
        """Every agent's checks of this name and type, as the columns that place
        them: the checks that could write one metrics series with a check of
        them. Rows, not checks: no relationship is loaded (an agent's checks
        would come with it) and the session's checks are left as they are."""
        result = await db.execute(
            select(
                Check.id,
                Check.agent_id,
                Check.display_name,
                Check.check_type,
                Check.target,
                Check.assignment_mode,
                Check.agent_selector,
            ).where(Check.display_name == display_name, Check.check_type == check_type)
        )
        return result.all()

    @staticmethod
    async def name_taken(
        db: AsyncSession, agent_id: UUID, display_name: str, *, except_id: UUID | None
    ) -> bool:
        """Whether another check of the agent than `except_id` has the name."""
        query = select(Check.id).where(
            Check.agent_id == agent_id, Check.display_name == display_name
        )
        if except_id is not None:
            query = query.where(Check.id != except_id)
        result = await db.execute(query.limit(1))
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def get_with_agent_by_ids(
        db: AsyncSession, check_ids: list[UUID]
    ) -> Sequence[Check]:
        """Checks matching IDs with agent loaded."""
        if not check_ids:
            return []
        result = await db.execute(
            select(Check)
            .where(Check.id.in_(check_ids))
            .options(selectinload(Check.agent))
        )
        return result.scalars().all()

    @staticmethod
    async def bulk_delete_by_ids(db: AsyncSession, check_ids: list[UUID]) -> int:
        """Delete checks in bulk; the number deleted."""
        if not check_ids:
            return 0
        result = await db.execute(
            delete(Check).where(Check.id.in_(check_ids)).returning(Check.id)
        )
        return len(result.all())

    @staticmethod
    async def hold_disabled_heartbeats(
        db: AsyncSession, check_ids: list[UUID]
    ) -> Sequence[UUID]:
        """Which of `check_ids` are disabled heartbeats, all of `check_ids` held in
        id order first, as `bulk_set_enabled` holds them."""
        if not check_ids:
            return []
        await CheckCRUD._lock_in_id_order(db, Check.id.in_(check_ids), key_share=True)
        found = await db.execute(
            select(Check.id).where(
                Check.id.in_(check_ids),
                Check.check_type == CheckType.HEARTBEAT,
                Check.enabled.is_(False),
            )
        )
        return found.scalars().all()

    @staticmethod
    async def bulk_set_enabled(
        db: AsyncSession, check_ids: list[UUID], enabled: bool
    ) -> int:
        """Bulk update enabled flag; the number of checks updated.

        The rows are locked in id order first (an UPDATE takes them in scan
        order), as a bulk delete and a report lock them.
        """
        if not check_ids:
            return 0
        await CheckCRUD._lock_in_id_order(db, Check.id.in_(check_ids), key_share=True)
        result = await db.execute(
            update(Check)
            .where(Check.id.in_(check_ids))
            .values(enabled=enabled, updated_at=utc_now())
            .returning(Check.id)
        )
        return len(result.all())

    @staticmethod
    async def list_assignment_candidates(
        db: AsyncSession, agent_id: UUID, *, as_stored: bool = False
    ) -> list[Check]:
        """The checks that could run on `agent_id`: its own manual checks, and
        every replicate/distribute check (their selectors are matched in core).
        `as_stored` reads each as committed now, even one the session already
        holds (a judgement made under a lock reads what the lock waited for).

        Another agent's manual check can never be assigned here, so it is not
        read: this runs on every agent's check sync.
        """
        result = await db.execute(
            select(Check)
            .execution_options(populate_existing=as_stored)
            .where(
                or_(
                    and_(
                        Check.assignment_mode == AssignmentMode.MANUAL,
                        Check.agent_id == agent_id,
                    ),
                    Check.assignment_mode.in_(
                        [AssignmentMode.REPLICATE, AssignmentMode.DISTRIBUTE]
                    ),
                )
            )
        )
        return list(result.scalars().all())

    @staticmethod
    async def list_enabled(db: AsyncSession) -> list[Check]:
        """Every enabled check."""
        # unbounded-reads: the silence pass resolves every enabled check's assigned agents; all are the input
        result = await db.execute(select(Check).where(Check.enabled.is_(True)))
        return list(result.scalars().all())

    @staticmethod
    async def list_run_by_agents(db: AsyncSession) -> Sequence[Check]:
        """Every check an agent runs, disabled ones too, by agent and name."""
        # unbounded-reads: each is asked where it connects, which is in its encrypted settings, so all are the input
        result = await db.execute(
            select(Check)
            .where(Check.check_type != CheckType.HEARTBEAT)
            .order_by(Check.agent_id, Check.display_name)
        )
        return result.scalars().all()

    @staticmethod
    async def list_placed_owned_by(db: AsyncSession, agent_id: UUID) -> list[Check]:
        """The enabled replicate and distribute checks `agent_id` owns: those its
        delete takes from whichever agents run them."""
        # unbounded-reads: each is resolved to the agents that run it, so all are the input
        result = await db.execute(
            select(Check).where(
                Check.agent_id == agent_id,
                Check.enabled.is_(True),
                Check.assignment_mode != AssignmentMode.MANUAL,
            )
        )
        return list(result.scalars().all())

    @staticmethod
    async def list_series_names(db: AsyncSession) -> list[SeriesName]:
        """What every check's metrics series are labelled with, less its target
        (encrypted, so not read here)."""
        # unbounded-reads: each scrape drops the series of the checks no longer here, so all are the input, narrow columns
        result = await db.execute(
            select(
                Check.id,
                Check.display_name,
                Check.check_type,
                Check.assignment_mode,
                Check.agent_id,
                Agent.agent_name,
                Heartbeat.last_success,
                Heartbeat.last_result_at,
                Check.latency_warn_ms,
            )
            .outerjoin(
                Heartbeat,
                and_(Heartbeat.check_id == Check.id, Check.enabled.is_(True)),
            )
            .outerjoin(
                Agent, and_(Agent.id == Check.agent_id, Agent.is_server.is_(True))
            )
        )
        return [
            SeriesName(
                check_id,
                name,
                kind,
                agent_id if mode == AssignmentMode.MANUAL else None,
                owner,
                last_success,
                last_result_at,
                has_limit=limit is not None,
            )
            for check_id, name, kind, mode, agent_id, owner, last_success, last_result_at, limit in result
        ]

    @staticmethod
    async def list_dependents(
        db: AsyncSession, parent_check_id: UUID
    ) -> Sequence[Check]:
        """Checks that depend on the given parent.

        Args:
            db: Database session.
            parent_check_id: The parent whose children to list.

        Returns:
            The dependent checks.
        """
        result = await db.execute(
            select(Check).where(Check.depends_on_check_id == parent_check_id)
        )
        return list(result.scalars().all())

    @staticmethod
    async def count_dependents(db: AsyncSession, parent_check_id: UUID) -> int:
        result = await db.execute(
            select(func.count(Check.id)).where(
                Check.depends_on_check_id == parent_check_id
            )
        )
        return result.scalar_one()

    @staticmethod
    async def count_dependents_bulk(
        db: AsyncSession, parent_check_ids: list[UUID]
    ) -> dict[UUID, int]:
        if not parent_check_ids:
            return {}
        result = await db.execute(
            select(Check.depends_on_check_id, func.count(Check.id))
            .where(Check.depends_on_check_id.in_(parent_check_ids))
            .group_by(Check.depends_on_check_id)
        )
        # The WHERE ... IN (parent ids) means no group key is NULL; mypy cannot
        # read that through the nullable column, so the comprehension narrows.
        return {parent: n for parent, n in result if parent is not None}

    @staticmethod
    async def count_for_agents_seen_since(db: AsyncSession, cutoff: datetime) -> int:
        """Count checks belonging to agents whose last_seen is >= cutoff."""
        result = await db.execute(
            select(func.count(Check.id))
            .join(Agent, Check.agent_id == Agent.id)
            .where(Agent.last_seen >= cutoff)
        )
        return result.scalar_one()

    @staticmethod
    async def count_by_agent(
        db: AsyncSession, agent_ids: Sequence[UUID]
    ) -> dict[UUID, tuple[int, int]]:
        """agent_id -> (checks, enabled checks), one grouped query for them all.

        Agents with no checks are absent.
        """
        if not agent_ids:
            return {}
        result = await db.execute(
            select(
                Check.agent_id,
                func.count(Check.id),
                func.count(Check.id).filter(Check.enabled.is_(True)),
            )
            .where(Check.agent_id.in_(agent_ids))
            .group_by(Check.agent_id)
        )
        return {agent_id: (total, enabled) for agent_id, total, enabled in result.all()}

    @staticmethod
    async def count_all(db: AsyncSession) -> int:
        """Total check count (including internal/system checks)."""
        result = await db.execute(select(func.count(Check.id)))
        return result.scalar_one()

    @staticmethod
    async def get_distinct_check_types(db: AsyncSession) -> list[str]:
        """
        Get all unique check types from checks.

        Args:
            db: Database session

        Returns:
            Sorted list of unique check type strings
        """
        query = select(Check.check_type).distinct().order_by(Check.check_type)
        # unbounded-reads: DISTINCT over the check-type catalogue: one row per type
        result = await db.execute(query)
        return [row[0] for row in result.all()]

    @staticmethod
    async def get_all_check_tags(db: AsyncSession) -> list[str]:
        """
        Get all unique tags from all checks.

        Args:
            db: Database session

        Returns:
            Sorted list of unique tag strings
        """
        query = select(Check.tags).where(Check.tags.isnot(None))
        result = await db.execute(query)

        all_tags = set()
        for row in result:
            if row[0]:
                all_tags.update(row[0])

        return sorted(all_tags)

    @staticmethod
    async def get_all_tags_combined(db: AsyncSession) -> list[str]:
        """
        Get all distinct tags from both checks (array) and agents (comma-separated).

        Args:
            db: Database session

        Returns:
            Sorted list of unique tag strings
        """
        all_tags: set[str] = set()

        # Check tags (PostgreSQL array)
        checks_query = select(Check.tags).where(Check.tags.isnot(None))
        checks_result = await db.execute(checks_query)
        for row in checks_result.all():
            if row[0] and isinstance(row[0], list):
                all_tags.update(tag.strip() for tag in row[0] if tag and tag.strip())

        # Agent tags (PostgreSQL array)
        agents_query = select(Agent.tags).where(Agent.tags.isnot(None))
        agents_result = await db.execute(agents_query)
        for agent_row in agents_result.all():
            if agent_row[0]:
                all_tags.update(
                    tag.strip() for tag in agent_row[0] if tag and tag.strip()
                )

        return sorted(all_tags)

    @staticmethod
    async def get_checks_by_ids(db: AsyncSession, check_ids: list[UUID]) -> list[Check]:
        """
        Get multiple checks by their IDs with agent relationship loaded.

        Args:
            db: Database session
            check_ids: List of check UUIDs

        Returns:
            List of Check objects with agent loaded
        """
        if not check_ids:
            return []

        query = (
            select(Check)
            .where(Check.id.in_(check_ids))
            .options(selectinload(Check.agent))
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    @staticmethod
    async def share_lock_checks(db: AsyncSession, check_ids: list[UUID]) -> list[Check]:
        """`check_ids`' checks, each held FOR SHARE until the transaction ends.

        A change to a held check (its type, say) waits for this transaction, so
        what was judged of it stays true until the judged write commits. NOWAIT:
        a check another transaction is changing raises at once (PostgreSQL
        lock_not_available, 55P03) rather than waiting, so this read never
        waits on a check writer, and never deadlocks with one. The savepoint
        keeps the caller's transaction usable after that refusal; the locks
        taken inside it are held to the transaction's end.
        """
        if not check_ids:
            return []
        async with db.begin_nested():
            result = await db.execute(
                select(Check)
                .where(Check.id.in_(check_ids))
                .order_by(Check.id)
                .with_for_update(read=True, nowait=True)
                # The locked row's values, not a copy this session loaded earlier.
                .execution_options(populate_existing=True)
            )
            return list(result.scalars().all())
