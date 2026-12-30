"""
Agent CRUD - database queries for agent operations.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    Uuid,
    and_,
    any_,
    case,
    delete,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.core.datetime_utils import utc_now
from app.core.exceptions import AgentBusyException, DuplicateResourceException
from app.crud._like import LIKE_ESCAPE, contains_pattern
from app.crud._request_wait import (
    refused_past_request_wait,
    refused_past_statement_timeout,
    within_request_wait,
)
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import AgentApprovalStatus

# Statuses the stale-agent cleanup never deletes: the server refuses such an
# agent, so its last_seen stops moving whether or not it still runs, and a
# delete would let a running install register again as pending.
_KEPT_WHEN_STALE = (
    AgentApprovalStatus.PAUSED,
    AgentApprovalStatus.DISABLED,
    AgentApprovalStatus.REJECTED,
    AgentApprovalStatus.ARCHIVED,
)

# What the built-in row (`Agent.is_server`) is called, unless an agent has the name.
SERVER_AGENT_NAME = "LuxSwirl server"

# Statuses an agent is approved from: until it is, no key is made for it.
APPROVABLE_STATUSES = (AgentApprovalStatus.PENDING, AgentApprovalStatus.REJECTED)

NAME_INDEX = "ix_agents_agent_name"


async def _flush_name(db: AsyncSession, agent_name: str | None) -> None:
    """Write the session's changes, among them an agent named `agent_name`.

    Raises:
        DuplicateResourceException: another agent took that name since it was
            looked up, and the unique index refused it.
    """
    try:
        await db.flush()
    except IntegrityError as e:
        if NAME_INDEX in str(e.orig):
            raise DuplicateResourceException(
                f"Agent with name '{agent_name}' already exists"
            ) from e
        raise


class LivenessRow(NamedTuple):
    """What each scrape shows of an agent; all but its id and `last_seen` may be unset."""

    agent_id: UUID
    agent_name: str | None
    last_seen: datetime
    heartbeat_interval: int | None
    stored_reports_count: int | None
    dead_letter_count: int | None


class AgentCRUD:
    """Database queries for agents."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_agent(db: AsyncSession, agent: Agent) -> Agent:
        # Read before the flush: a refused flush expires the row.
        name = agent.agent_name
        db.add(agent)
        await _flush_name(db, name)
        await db.refresh(agent)
        return agent

    @staticmethod
    async def get_or_create_server_agent(db: AsyncSession) -> UUID:
        """The id of the built-in row that owns the checks no agent runs, made
        when there is none. Two requests at once make one: the second's insert
        waits for the first's, then does nothing."""
        found = select(Agent.id).where(Agent.is_server.is_(True))
        if (agent_id := await db.scalar(found)) is not None:
            return agent_id
        # A conflict on either unique index, the row's or its name's, does nothing:
        # the other request made the row, or an agent has the name.
        for name in (SERVER_AGENT_NAME, f"{SERVER_AGENT_NAME} {uuid4()}"):
            await db.execute(
                pg_insert(Agent)
                .values(
                    agent_name=name,
                    is_server=True,
                    approval_status=AgentApprovalStatus.DISABLED,
                )
                .on_conflict_do_nothing()
            )
            if (agent_id := await db.scalar(found)) is not None:
                return agent_id
        raise RuntimeError("The built-in agent row could not be made")

    @staticmethod
    async def save_agent(db: AsyncSession, agent: Agent) -> None:
        """Write an agent's changed fields."""
        await db.flush()

    @staticmethod
    async def save_and_reload_agent(db: AsyncSession, agent: Agent) -> Agent:
        """Write an agent's changed fields; the refreshed row.

        Raises:
            DuplicateResourceException: another agent has its new name.
        """
        await _flush_name(db, agent.agent_name)
        await db.refresh(agent)
        return agent

    @staticmethod
    async def delete_agent(db: AsyncSession, agent: Agent) -> None:
        await db.delete(agent)
        await db.flush()

    @staticmethod
    async def add_metric(db: AsyncSession, metric: AgentMetric) -> None:
        db.add(metric)
        await db.flush()

    @staticmethod
    async def get_stale_agent_names(db: AsyncSession, cutoff: datetime) -> list[str]:
        """Return names of agents whose last_seen is older than cutoff.

        A held agent (paused, disabled, rejected, archived) is kept whatever
        its age: the server refuses it, so its last_seen only grows older and
        says nothing of whether it still runs; deleting it would let a running
        install register again (`_KEPT_WHEN_STALE`).
        """
        result = await db.execute(
            select(Agent.agent_name).where(
                Agent.last_seen < cutoff,
                Agent.approval_status.not_in(_KEPT_WHEN_STALE),
            )
        )
        return [name for name in result.scalars().all() if name]

    @staticmethod
    async def claim_initial_api_key(
        db: AsyncSession, agent_id: UUID, key_hash: str, created_at: datetime
    ) -> Agent | None:
        """Store an agent's FIRST key hash, only while it has none; the agent, or None.

        One statement checks and writes, so two concurrent requests cannot both
        claim it. None means the agent has a key already, awaits approval, or
        does not exist.
        """
        return await db.scalar(
            update(Agent)
            .where(
                Agent.id == agent_id,
                Agent.api_key_hash.is_(None),
                Agent.approval_status.not_in(APPROVABLE_STATUSES),
            )
            .values(
                api_key_hash=key_hash,
                api_key_created_at=created_at,
                api_key_shown_at=created_at,
            )
            .returning(Agent)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def list_by_ids(db: AsyncSession, agent_ids: Collection[UUID]) -> list[Agent]:
        """Those of `agent_ids` there are, by name, whatever their status."""
        rows = await db.scalars(
            select(Agent).where(Agent.id.in_(agent_ids)).order_by(Agent.agent_name)
        )
        return list(rows)

    @staticmethod
    async def hold_many(db: AsyncSession, agent_ids: Collection[UUID]) -> list[Agent]:
        """Those of `agent_ids` there are, as stored now, held in id order until the
        transaction ends (a write of their checks is not held up)."""
        rows = await db.scalars(
            select(Agent)
            .where(Agent.id.in_(agent_ids))
            .order_by(Agent.id)
            .with_for_update(key_share=True, of=Agent)
            .execution_options(populate_existing=True)
        )
        return list(rows)

    @staticmethod
    async def set_clock_ahead(
        db: AsyncSession,
        agent_id: UUID,
        seconds: int | None,
        measured_at: datetime | None,
    ) -> bool:
        """Set how far ahead the agent's clock is (None, None: clear it);
        True when written (`_note`)."""
        return await AgentCRUD._note(
            db,
            agent_id,
            {"clock_ahead_seconds": seconds, "clock_ahead_at": measured_at},
        )

    @staticmethod
    async def set_clock_behind(
        db: AsyncSession, agent_id: UUID, seconds: int | None
    ) -> bool:
        """Set how far behind the agent's clock is (None: it is not); True when
        written (`_note`)."""
        return await AgentCRUD._note(db, agent_id, {"clock_behind_seconds": seconds})

    @staticmethod
    async def note_key_used(
        db: AsyncSession, agent_id: UUID, used_at: datetime
    ) -> bool:
        """Set when the agent's own key was last used; True when written (`_note`)."""
        return await AgentCRUD._note(db, agent_id, {"api_key_last_used": used_at})

    @staticmethod
    async def _note(
        db: AsyncSession, agent_id: UUID, values: dict[str, int | datetime | None]
    ) -> bool:
        """Write what an agent's request says of it by the way; True when written. A
        row another transaction holds for a write is skipped (False), never waited
        for: the note is not worth a wait toward the statement timeout, and the
        agent's next request writes it again."""
        free_row = (
            select(Agent.id)
            .where(Agent.id == agent_id)
            .with_for_update(key_share=True, skip_locked=True)
        )
        written = await db.scalar(
            update(Agent)
            .where(Agent.id.in_(free_row))
            .values(**values)
            .returning(Agent.id)
            .execution_options(synchronize_session=False)
        )
        return written is not None

    @staticmethod
    async def add_future_refusals(
        db: AsyncSession,
        agent_id: UUID,
        refused: int,
        refused_at: datetime,
        *,
        new_episode_before: datetime,
    ) -> None:
        """Count `refused` results refused as stamped ahead at `refused_at`.

        Per episode: when the agent's last refusal is older than
        `new_episode_before` (or it has none), the count starts again at
        `refused` and the episode at `refused_at`; otherwise it adds. Judged
        in the statement, on the row as it stands, so concurrent reports add
        up exactly.

        A plain update, never skipped: it waits for a heartbeat holding the
        row. The caller holds the row FOR KEY SHARE already (the report's
        admission), so it waits on the heartbeat alone, never behind an
        operator's FOR UPDATE queued after it (PostgreSQL lets a locker of
        the row past the tuple lock), and cannot deadlock with one."""
        new_episode = or_(
            Agent.last_future_refusal_at.is_(None),
            Agent.last_future_refusal_at < new_episode_before,
        )
        await db.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(
                future_refused_count=case(
                    (new_episode, refused),
                    else_=Agent.future_refused_count + refused,
                ),
                future_refused_since=case(
                    (new_episode, refused_at),
                    else_=func.coalesce(Agent.future_refused_since, refused_at),
                ),
                last_future_refusal_at=refused_at,
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def parents_among(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, UUID]:
        """The agents that depend on one of these checks, each with that check."""
        if not check_ids:
            return {}
        # unbounded-reads: a delete moves every agent that depends on what it removes
        rows = await db.execute(
            select(Agent.id, Agent.depends_on_check_id).where(
                Agent.depends_on_check_id == any_(literal(list(check_ids), ARRAY(Uuid)))
            )
        )
        return {agent_id: check_id for agent_id, check_id in rows if check_id}

    @staticmethod
    async def hold_parents_among(
        db: AsyncSession,
        check_ids: Collection[UUID],
        agent_ids: Collection[UUID],
        also: Collection[UUID] = (),
    ) -> dict[UUID, UUID] | None:
        """`parents_among` of these agents, each held in id order FOR NO KEY UPDATE, and
        the agents `also` held with them. A transaction with a statement timeout waits at
        most part of it; None when that wait ran out."""

        gone = set(check_ids)

        async def take() -> dict[UUID, UUID]:
            # unbounded-reads: a delete moves every agent that depends on what it removes
            rows = await db.execute(
                select(Agent.id, Agent.depends_on_check_id)
                .where(
                    or_(
                        Agent.id == any_(literal(list(also), ARRAY(Uuid))),
                        and_(
                            Agent.id == any_(literal(list(agent_ids), ARRAY(Uuid))),
                            Agent.depends_on_check_id
                            == any_(literal(list(check_ids), ARRAY(Uuid))),
                        ),
                    )
                )
                .order_by(Agent.id)
                .with_for_update(key_share=True)
            )
            return {
                agent_id: check_id for agent_id, check_id in rows if check_id in gone
            }

        return await within_request_wait(db, take)

    @staticmethod
    async def move_parents(
        db: AsyncSession, parents: Mapping[UUID, UUID | None]
    ) -> None:
        """Have each agent, its row held, depend on what `parents` gives it."""
        if parents:
            await db.execute(
                update(Agent),
                [
                    {"id": agent_id, "depends_on_check_id": check_id}
                    for agent_id, check_id in parents.items()
                ],
                execution_options={"synchronize_session": None},
            )

    @staticmethod
    async def list_stale_ids(db: AsyncSession, cutoff: datetime) -> list[UUID]:
        """The agents `lock_stale_agents` would lock, read unheld."""
        # unbounded-reads: the cleanup deletes every stale agent, whose checks' dependents it moves first
        rows = await db.scalars(
            select(Agent.id).where(
                Agent.last_seen < cutoff,
                Agent.approval_status.not_in(_KEPT_WHEN_STALE),
            )
        )
        return list(rows)

    @staticmethod
    async def lock_stale_agents(db: AsyncSession, cutoff: datetime) -> list[UUID]:
        """Lock the agents with last_seen older than cutoff, and their checks;
        their ids, for the caller to fail their jobs and delete them
        (`cleanup_core_service.delete_stale_agents`).

        A held agent is kept, as in `get_stale_agent_names`. The checks the
        cascade will remove are locked in id order first (it removes them agent
        by agent), as a report locks the checks its results reference: the two
        never wait on each other in a cycle. Then the agents, in id order,
        before their jobs, as a result, a start or a dispatch take them.
        """
        stale = (
            Agent.last_seen < cutoff,
            Agent.approval_status.not_in(_KEPT_WHEN_STALE),
        )
        await db.execute(
            select(Check.id)
            .where(Check.agent_id.in_(select(Agent.id).where(*stale)))
            .order_by(Check.id)
            .with_for_update()
        )
        return list(
            (
                await db.execute(
                    select(Agent.id).where(*stale).order_by(Agent.id).with_for_update()
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def delete_by_ids(db: AsyncSession, agent_ids: list[UUID]) -> int:
        """Delete the agents `agent_ids`; the number deleted."""
        if not agent_ids:
            return 0
        result = await db.execute(
            delete(Agent).where(Agent.id.in_(agent_ids)).returning(Agent.id)
        )
        return len(result.all())

    @staticmethod
    async def list_active(db: AsyncSession) -> list[Agent]:
        """Return the active (approved, not paused or disabled) agents."""
        # unbounded-reads: the distribute pool: a distributed check is hashed over every active agent matching its selector, so all are the input
        result = await db.execute(
            select(Agent).where(Agent.approval_status == AgentApprovalStatus.ACTIVE)
        )
        return list(result.scalars().all())

    @staticmethod
    async def list_active_unloaded(db: AsyncSession) -> list[Agent]:
        """The active agents' own columns, none of their relations: what a
        selector match and a distributed check's owner read."""
        # unbounded-reads: a selector is matched over every active agent, so all are the input
        result = await db.execute(
            select(Agent)
            .where(Agent.approval_status == AgentApprovalStatus.ACTIVE)
            .options(lazyload("*"))
        )
        return list(result.scalars().all())

    @staticmethod
    async def lock(db: AsyncSession, agent_id: UUID) -> None:
        """Hold `agent_id`'s row until the transaction ends, and reload it as
        stored now: a second writer of the same row waits rather than writing
        under a decision this one is about to make."""
        await db.execute(
            select(Agent)
            .where(Agent.id == agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def lock_without_key(db: AsyncSession, agent_id: UUID) -> None:
        """Hold `agent_id`'s row FOR NO KEY UPDATE until the transaction ends,
        and reload it as stored now: a `lock` (an approval, a revoke, a status
        change) and another such hold wait for each other, while a FOR KEY
        SHARE reader (a report's admission, a write of the agent's checks)
        neither waits for it nor holds it up."""
        await db.execute(
            select(Agent)
            .where(Agent.id == agent_id)
            # key_share on a write lock is PostgreSQL's FOR NO KEY UPDATE.
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def lock_for_heartbeat(db: AsyncSession, agent_id: UUID) -> None:
        """`lock_without_key` for a heartbeat, which another write of the row (a
        delete, say) holds up to the end of the statement timeout.

        Raises:
            AgentBusyException: That wait ran out; the transaction is over.
        """
        async with refused_past_statement_timeout(AgentBusyException):
            await AgentCRUD.lock_without_key(db, agent_id)

    @staticmethod
    async def hold_admission(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[AgentApprovalStatus, str | None] | None:
        """`key_share_admission` for an agent's request, which waits for a write that
        holds the row (a delete of the agent, say) at most part of its statement
        timeout.

        Raises:
            AgentBusyException: That wait ran out; the transaction is over.
        """
        async with refused_past_request_wait(db, AgentBusyException):
            return await AgentCRUD.key_share_admission(db, agent_id)

    @staticmethod
    async def key_share_admission(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[AgentApprovalStatus, str | None] | None:
        """The agent's status and key hash as stored now, its row locked FOR KEY
        SHARE to the transaction's end; None if it no longer exists.

        FOR KEY SHARE is the lock an insert of a row referencing the agent
        takes, so a delete waits for this transaction, and so does a `lock`
        (FOR UPDATE) of the row: a revoke, a regenerate or a status change
        cannot commit between this read and the transaction's end. A plain
        update that changes no key and takes no `lock` does not wait. Read
        as columns, so it is never answered from the session's copy of the row.
        """
        row = (
            await db.execute(
                select(Agent.approval_status, Agent.api_key_hash)
                .where(Agent.id == agent_id)
                .with_for_update(read=True, key_share=True)
            )
        ).one_or_none()
        return None if row is None else (row.approval_status, row.api_key_hash)

    @staticmethod
    async def get_by_id_with_checks(db: AsyncSession, agent_id: UUID) -> Agent | None:
        """Fetch agent by id with checks loaded; never the built-in row, so to
        everything that reads, changes or deletes an agent it does not exist."""
        result = await db.execute(
            select(Agent)
            .where(Agent.id == agent_id)
            .options(selectinload(Agent.checks))
        )
        agent = result.scalar_one_or_none()
        return None if agent is None or agent.is_server else agent

    @staticmethod
    async def get_by_id_unloaded(db: AsyncSession, agent_id: UUID) -> Agent | None:
        """The agent's own columns, none of its relations: for a write that reads it
        once a check, which would read all its checks each time. Never the built-in
        row."""
        result = await db.execute(
            select(Agent).where(Agent.id == agent_id).options(lazyload("*"))
        )
        agent = result.scalar_one_or_none()
        return None if agent is None or agent.is_server else agent

    @staticmethod
    async def get_by_name_with_checks(
        db: AsyncSession, agent_name: str
    ) -> Agent | None:
        """Fetch agent by agent_name with checks loaded; never the built-in row."""
        result = await db.execute(
            select(Agent)
            .where(Agent.agent_name == agent_name)
            .options(selectinload(Agent.checks))
        )
        agent = result.scalar_one_or_none()
        return None if agent is None or agent.is_server else agent

    @staticmethod
    async def list_filtered_paginated(
        db: AsyncSession,
        *,
        active_only: bool = False,
        active_window_minutes: int = 10,
        search: str | None = None,
        exclude_pending: bool = False,
        archived: bool = False,
        rejected: bool = False,
        skip: int = 0,
        limit: int = 100,
    ) -> tuple[list[Agent], int]:
        """Paginated list of agents with filters. Returns (agents, total).

        Archived agents are left out, unless `archived`, which lists only them.
        `rejected` lists only the rejected ones; with `archived`, both.
        """
        query = select(Agent).options(selectinload(Agent.checks))
        only = [
            status
            for status, asked in (
                (AgentApprovalStatus.ARCHIVED, archived),
                (AgentApprovalStatus.REJECTED, rejected),
            )
            if asked
        ]
        conditions = [
            Agent.approval_status.in_(only)
            if only
            else Agent.approval_status != AgentApprovalStatus.ARCHIVED,
            Agent.is_server.is_(False),
        ]
        if active_only:
            cutoff_time = utc_now() - timedelta(minutes=active_window_minutes)
            conditions.append(Agent.last_seen >= cutoff_time)
        if exclude_pending and not only:
            conditions.append(Agent.approval_status.not_in(["pending", "rejected"]))
        if search:
            pattern = contains_pattern(search)
            conditions.append(
                or_(
                    Agent.agent_name.ilike(pattern, escape=LIKE_ESCAPE),
                    Agent.hostname.ilike(pattern, escape=LIKE_ESCAPE),
                    Agent.ip_address.ilike(pattern, escape=LIKE_ESCAPE),
                )
            )
        if conditions:
            query = query.where(*conditions)

        total_result = await db.execute(
            select(func.count()).select_from(query.subquery())
        )
        total = total_result.scalar_one()

        result = await db.execute(
            query.offset(skip)
            .limit(limit)
            .order_by(
                Agent.agent_name.asc().nullslast(), Agent.hostname.asc().nullslast()
            )
        )
        return list(result.scalars().all()), total

    @staticmethod
    async def count_pending(db: AsyncSession) -> int:
        """Count agents with approval_status == 'pending'."""
        result = await db.execute(
            select(func.count())
            .select_from(Agent)
            .where(Agent.approval_status == "pending")
        )
        return result.scalar_one()

    @staticmethod
    async def count_all(db: AsyncSession) -> int:
        """Total agent count (all approval states)."""
        result = await db.execute(
            select(func.count()).select_from(Agent).where(Agent.is_server.is_(False))
        )
        return result.scalar_one()

    @staticmethod
    async def list_pending(db: AsyncSession) -> list[Agent]:
        """All pending agents ordered by created_at desc."""
        result = await db.execute(
            select(Agent)
            .where(Agent.approval_status == "pending")
            .order_by(Agent.created_at.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_liveness_rows(
        db: AsyncSession,
    ) -> list[LivenessRow]:
        """What each scrape shows of every agent not archived, heard from or not."""
        # unbounded-reads: the agent gauges of each scrape: the whole fleet, six narrow columns
        result = await db.execute(
            select(
                Agent.id,
                Agent.agent_name,
                Agent.last_seen,
                Agent.heartbeat_interval,
                Agent.stored_reports_count,
                Agent.dead_letter_count,
            ).where(
                Agent.approval_status != AgentApprovalStatus.ARCHIVED,
                Agent.is_server.is_(False),
            )
        )
        return [LivenessRow(*row) for row in result]

    @staticmethod
    async def count_seen_since(db: AsyncSession, cutoff: datetime) -> int:
        """How many agents have a last_seen >= cutoff."""
        result = await db.execute(
            select(func.count())
            .select_from(Agent)
            .where(Agent.last_seen >= cutoff, Agent.is_server.is_(False))
        )
        return result.scalar_one()

    @staticmethod
    async def list_seen_since(db: AsyncSession, cutoff: datetime) -> list[Agent]:
        """All agents whose last_seen is >= cutoff."""
        result = await db.execute(
            select(Agent).where(Agent.last_seen >= cutoff, Agent.is_server.is_(False))
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_latest_metric(db: AsyncSession, agent_id: UUID) -> AgentMetric | None:
        """Latest agent metric for one agent.

        Production reads the fleet in one round-trip through `get_latest_metrics`
        below. This single-agent form is kept deliberately as that query's
        equivalence oracle in tests/agents/test_latest_metrics_batch.py — a
        batched query with no reference implementation to pin it against is how
        a batching rewrite silently starts reporting the wrong sample. It is the
        reference the batched shape is checked against, not a leftover caller.
        """
        result = await db.execute(
            select(AgentMetric)
            .where(AgentMetric.agent_id == agent_id)
            .order_by(AgentMetric.timestamp.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_latest_metrics(
        db: AsyncSession, agent_ids: Sequence[UUID]
    ) -> dict[UUID, AgentMetric]:
        """Latest metric per agent, in one round-trip.

        DISTINCT ON keeps the first row per agent under the same ordering the
        single-agent read uses, so the Prometheus rebuild costs one query
        instead of one per agent.

        Args:
            db: Database session.
            agent_ids: The agents to fetch for.

        Returns:
            agent_id -> its most recent AgentMetric, omitting agents with none.
        """
        if not agent_ids:
            return {}
        result = await db.execute(
            select(AgentMetric)
            .where(AgentMetric.agent_id.in_(agent_ids))
            .order_by(AgentMetric.agent_id, AgentMetric.timestamp.desc())
            .ext(distinct_on(AgentMetric.agent_id))
        )
        return {metric.agent_id: metric for metric in result.scalars()}

    @staticmethod
    async def get_clock_lags(
        db: AsyncSession, agent_ids: Collection[UUID]
    ) -> dict[UUID, timedelta]:
        """How far behind the server's each of these agents' clocks runs, those
        that run behind alone, in one read."""
        result = await db.execute(
            select(Agent.id, Agent.clock_behind_seconds).where(
                Agent.id.in_(agent_ids), Agent.clock_behind_seconds > 0
            )
        )
        return {agent_id: timedelta(seconds=behind or 0) for agent_id, behind in result}

    @staticmethod
    async def get_hostnames_by_ids(
        db: AsyncSession, agent_ids: Sequence[UUID]
    ) -> dict[UUID, str]:
        """Hostname per agent, in one round-trip.

        Selects the two columns rather than whole Agent rows: the caller wants
        a label, and a page of jobs can span every agent in the fleet.

        Args:
            db: Database session.
            agent_ids: The agents to fetch for.

        Returns:
            agent_id -> hostname, omitting agents that do not exist.
        """
        if not agent_ids:
            return {}
        result = await db.execute(
            select(Agent.id, Agent.hostname).where(Agent.id.in_(agent_ids))
        )
        return {row.id: row.hostname for row in result}

    @staticmethod
    async def get_admitted_agents(db: AsyncSession) -> list[Agent]:
        """
        Get all admitted agents — those past registration triage.

        Returns agents whose approval_status is active, paused, or disabled
        (pending, rejected and archived are left out). "Admitted" not
        "approved": only `active` agents are operationally approved — paused
        and disabled agents are blocked from submitting but retain historical
        results, so they belong in result-filter dropdowns (the sole callers).
        An archived agent is out of use, so it is hidden there too.

        Args:
            db: Database session

        Returns:
            List of admitted Agent objects ordered by name
        """
        query = (
            select(Agent)
            .where(
                Agent.approval_status.not_in(
                    [
                        AgentApprovalStatus.PENDING,
                        AgentApprovalStatus.REJECTED,
                        AgentApprovalStatus.ARCHIVED,
                    ]
                ),
                Agent.is_server.is_(False),
            )
            .order_by(Agent.agent_name)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    @staticmethod
    async def get_active_agent_count(db: AsyncSession, minutes: int = 10) -> int:
        """
        Get count of agents seen within the given time window.

        Args:
            db: Database session
            minutes: Time window in minutes

        Returns:
            Number of active agents
        """
        query = select(func.count(Agent.id)).where(
            Agent.last_seen >= utc_now() - timedelta(minutes=minutes),
            Agent.is_server.is_(False),
        )
        result = await db.execute(query)
        return result.scalar_one()

    @staticmethod
    async def get_agent_metrics(
        db: AsyncSession, agent_ids: Sequence[UUID], cutoff_time: datetime
    ) -> Sequence[AgentMetric]:
        """Every listed agent's metrics since cutoff, by agent then oldest first."""
        if not agent_ids:
            return []
        result = await db.execute(
            select(AgentMetric)
            .where(
                AgentMetric.agent_id.in_(agent_ids),
                AgentMetric.timestamp >= cutoff_time,
            )
            .order_by(AgentMetric.agent_id, AgentMetric.timestamp.asc())
        )
        return list(result.scalars().all())
