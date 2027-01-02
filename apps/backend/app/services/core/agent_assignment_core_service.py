"""
Agent Assignment Service - handles tag-based check assignment logic.

Implements REPLICATE and DISTRIBUTE modes for checks.
"""

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_features import CHECK_FEATURES, can_judge
from app.core.check_placement import Placement, selects, unreadable
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    CheckBusyException,
    ValidationException,
)
from app.core.liveness import handed_off, handed_off_at
from app.core.synthetic_guard import SYNTHETIC, require_admin_actor
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode, CheckType
from app.shared.agent_protocol import FEATURE_SECRETS
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent_assignment")


class _Placed(Protocol):
    """What says where a check runs: a check row, or its `PlacedCheck`."""

    @property
    def id(self) -> UUID: ...
    @property
    def agent_selector(self) -> dict[str, Any] | None: ...
    @property
    def needed_features(self) -> frozenset[str]: ...


class AgentAssignmentCoreService:
    """Service for agent assignment logic."""

    @staticmethod
    def agent_matches_selector(agent: Agent, selector: dict[str, Any] | None) -> bool:
        """
        Check if agent matches the given selector. One stored that no rule
        reads matches no agent (`app.core.check_placement.selects`).

        Args:
            agent: Agent to check
            selector: Selector dict with "agent_ids" or "tags" keys

        Returns:
            True if agent matches selector

        Examples:
            {"agent_ids": ["agent1", "agent2"]} - matches specific agents
            {"tags": ["role:monitor", "region:us-east"]} - matches agents with ALL these tags
        """
        return selects(selector, agent.agent_name, agent.tags)

    @staticmethod
    def _log_unreadable(check: Check) -> None:
        """Name a check placed by a stored selector no rule reads: it runs nowhere."""
        if check.assignment_mode != AssignmentMode.MANUAL and unreadable(
            check.agent_selector
        ):
            logger.warning(
                "The check's agent selector cannot be read, so no agent runs it: "
                "edit the check to set it again",
                extra={"check_id": str(check.id), "agent_id": str(check.agent_id)},
            )

    @staticmethod
    def _hrw_score(check: _Placed, agent: Agent) -> tuple[int, str]:
        """`agent`'s rendezvous weight for `check`: the highest wins."""
        digest = hashlib.sha256(f"{check.id}:{agent.id}".encode()).digest()
        # Tie-break on the agent UUID (unique, stable) so the result is fully
        # deterministic even in the astronomically unlikely digest tie.
        return (int.from_bytes(digest, "big"), str(agent.id))

    @staticmethod
    def get_assigned_agent_for_check(
        check: _Placed,
        available_agents: Sequence[Agent],
    ) -> Agent | None:
        """
        Determine which agent should run a check in DISTRIBUTE mode.

        Uses rendezvous (highest-random-weight / HRW) hashing keyed on the
        immutable UUIDs: each candidate agent is scored by
        ``sha256("{check.id}:{agent.id}")`` and the highest score wins.

        Because sha256 is process-independent and the keys are the stable UUIDs
        (not the editable, non-unique ``display_name``), the same check
        deterministically maps to the same agent across server restarts, worker
        processes, and replicas. When the agent pool changes, only the checks
        owned by the departing agent move (the HRW property) — unlike modulo
        hashing, which reshuffles every check on any pool-size change.

        Args:
            check: The check to assign
            available_agents: List of agents matching the selector

        Returns:
            Agent that should run this check, or None if no agents available
        """
        if not available_agents:
            return None
        return max(
            available_agents,
            key=lambda agent: AgentAssignmentCoreService._hrw_score(check, agent),
        )

    @staticmethod
    def distribute_owner(
        check: Check, pool: Sequence[Agent], now: datetime
    ) -> Agent | None:
        """The agent of `pool` (the active agents matching the check's
        selector) that runs a distributed check.

        The highest-weighted agent that is online (`app.core.liveness`), so an
        agent that misses its heartbeats or shuts down hands its checks to the
        others and takes them back at its next heartbeat. When the whole pool is offline
        the check stays with its first choice: nothing is running it, and the
        silence alerts name that agent's outage.
        """
        online = [agent for agent in pool if not handed_off(agent, now)]
        return AgentAssignmentCoreService.get_assigned_agent_for_check(
            check, online or pool
        )

    @staticmethod
    def handed_over_at(
        check: Check, pool: Sequence[Agent], now: datetime
    ) -> datetime | None:
        """When a distributed check moved to the agent now running it, or None
        when it runs on its first choice.

        Every agent weighted above the current owner is handed off; the check
        moved when the last of them was.
        """
        owner = AgentAssignmentCoreService.distribute_owner(check, pool, now)
        if owner is None:
            return None
        owner_score = AgentAssignmentCoreService._hrw_score(check, owner)
        above = [
            agent
            for agent in pool
            if AgentAssignmentCoreService._hrw_score(check, agent) > owner_score
        ]
        if not above:
            return None
        return max(handed_off_at(agent) for agent in above)

    @staticmethod
    def filter_agents_by_selector(
        agents: Sequence[Agent],
        selector: dict[str, Any] | None,
    ) -> Sequence[Agent]:
        """Filter an already-loaded agent list by a selector.

        The selector match is pure Python over the full agent list, so a caller
        resolving many checks loads the agents once and filters per selector
        rather than re-reading the table for each one.

        Args:
            agents: The full agent list.
            selector: Selector dict, or None to match nothing.

        Returns:
            The agents matching the selector.
        """
        if not selector:
            return []
        return [
            agent
            for agent in agents
            if AgentAssignmentCoreService.agent_matches_selector(agent, selector)
        ]

    @staticmethod
    def runners(check: _Placed, active_agents: Sequence[Agent]) -> list[Agent]:
        """The agents of `active_agents` a check placed by selector runs on: those
        its selector matches that can judge it, so one that cannot never takes it
        from one that can. When none can, all of them: nothing runs it, and the
        silence alerts name them."""
        matched = AgentAssignmentCoreService.filter_agents_by_selector(
            active_agents, check.agent_selector
        )
        able = [a for a in matched if can_judge(a.features, check.needed_features)]
        return able or list(matched)

    @staticmethod
    @spanned(ids=("agent_id", "check_id"))
    async def may_report_for_check(
        db: AsyncSession, agent_id: UUID, check_id: UUID
    ) -> bool:
        """Whether `agent_id` may post data for `check_id`.

        The same answer `get_reportable_checks` gives a report.

        Raises:
            AgentNotFoundException: If the agent does not exist
        """
        agent = await AgentCRUD.get_by_id(db, agent_id)
        if agent is None:
            raise AgentNotFoundException(str(agent_id))
        checks = await AgentAssignmentCoreService.get_reportable_checks(db, agent)
        return any(check.id == check_id for check in checks)

    @staticmethod
    @spanned()
    async def synthetic_checks_reaching(db: AsyncSession, agent: Agent) -> set[UUID]:
        """The synthetic checks `agent` is placed to run, as it stands now:
        the checks read as committed, not as the session last loaded them.

        Its own manual ones, and every replicate or distribute one whose selector
        it matches (a distribute check's turn moves within its pool, so the whole
        pool is reached). A synthetic check runs arbitrary code, so changing this
        set is an admin's, as changing the check itself is.
        """
        return AgentAssignmentCoreService.synthetic_checks_among(
            agent, await AgentAssignmentCoreService.placement_candidates(db, agent)
        )

    @staticmethod
    def _renames_or_retags(agent: Agent, update_data: Mapping[str, Any]) -> bool:
        """Whether `update_data` gives the agent a name or tags other than the
        ones it holds: what can move a synthetic check placed by selector."""
        return any(
            field in update_data and update_data[field] != getattr(agent, field)
            for field in ("agent_name", "tags")
        )

    @staticmethod
    @spanned()
    async def apply_agent_change(
        db: AsyncSession,
        agent: Agent,
        update_data: Mapping[str, Any],
        *,
        actor_is_admin: bool,
    ) -> Agent:
        """Set `update_data` on `agent`; the agent as changed.

        A new name or new tags can put the agent in (or take it out of) a
        synthetic check's selector: that change of where code runs is an
        admin's. A non-admin's is judged under the placement lock, then the
        agent's row FOR NO KEY UPDATE (`CheckCRUD.hold_agent_for_placement`,
        which a writer of the agent's checks never holds up), on the agent and
        the checks as committed: a write placing a synthetic check by a
        selector (whose owner's guard this does not take), and a change of the
        agent itself, are waited for and seen. A name and tags sent as stored
        move nothing and take neither.

        Raises:
            CheckBusyException: a request's wait for a lock ran out.
            AuthorizationException: a non-admin's change moves a synthetic check.
        """
        judged = not actor_is_admin and AgentAssignmentCoreService._renames_or_retags(
            agent, update_data
        )
        if judged and not await CheckCRUD.hold_placement(db):
            raise CheckBusyException()
        # A check's row before an agent's, as a delete of the check takes them.
        parent_id = update_data.get("depends_on_check_id")
        if parent_id is not None and parent_id != agent.depends_on_check_id:
            await AgentAssignmentCoreService._hold_parent(db, agent, parent_id)
        if judged:
            if not await CheckCRUD.hold_agent_for_placement(db, agent.id):
                raise CheckBusyException()
            stored = await AgentCRUD.get_by_id(db, agent.id)
            if stored is None:
                raise AgentNotFoundException(str(agent.id))
            agent = stored
            judged = AgentAssignmentCoreService._renames_or_retags(agent, update_data)
        # The checks are read once, as committed, before the agent changes
        # (the read reloads what it touches), and judged before and after.
        candidates = (
            await AgentAssignmentCoreService.placement_candidates(db, agent)
            if judged
            else []
        )
        before = AgentAssignmentCoreService.synthetic_checks_among(agent, candidates)
        for field, value in update_data.items():
            setattr(agent, field, value)
        if judged and before != AgentAssignmentCoreService.synthetic_checks_among(
            agent, candidates
        ):
            require_admin_actor(actor_is_admin=actor_is_admin)
        return agent

    @staticmethod
    @spanned()
    async def _hold_parent(db: AsyncSession, agent: Agent, parent_id: UUID) -> None:
        """Hold the check `agent` is to depend on, FOR KEY SHARE, once it may.

        Raises:
            CheckBusyException: A delete holds the check past a request's wait.
            ValidationException: There is no such check, it is a heartbeat, or no other
                agent runs it: it would say nothing while the agent is silent.
        """
        if not await CheckCRUD.hold_existing(db, [parent_id]):
            raise ValidationException(f"Parent check {parent_id} not found")
        parent = await CheckCRUD.get_as_stored(db, parent_id)
        if parent is None or parent.check_type == CheckType.HEARTBEAT:
            raise ValidationException("An agent cannot depend on a heartbeat")
        if set(await AgentAssignmentCoreService.agents_running(db, parent)) == {
            agent.id
        }:
            # Not by its name: who may change an agent may not be one to read checks.
            raise ValidationException(
                "That check runs on this agent alone, so it says nothing while the agent "
                "is silent: choose a check another agent runs"
            )

    @staticmethod
    @spanned()
    async def placement_candidates(db: AsyncSession, agent: Agent) -> list[Check]:
        """The checks that could run on `agent`, each read as committed now
        (reloaded over what the session holds, the agents they load with too):
        read it before changing the agent, whose unwritten changes the reload
        would drop."""
        return await CheckCRUD.list_assignment_candidates(db, agent.id, as_stored=True)

    @staticmethod
    @spanned()
    async def checks_placed_here(db: AsyncSession, agent: Agent) -> list[Check]:
        """The checks `agent` runs as they are placed, whoever owns them, the disabled
        ones and those of a distribute check's whole pool too."""
        return [
            check
            for check in await CheckCRUD.list_assignment_candidates(db, agent.id)
            if check.assignment_mode == AssignmentMode.MANUAL
            or AgentAssignmentCoreService.agent_matches_selector(
                agent, check.agent_selector
            )
        ]

    @staticmethod
    @spanned()
    async def runs_scripts(db: AsyncSession, agent: Agent) -> bool:
        """Whether a synthetic check is placed to run on `agent`, as the session holds
        the checks: what a save has changed and not written stays as it is."""
        candidates = await CheckCRUD.list_assignment_candidates(db, agent.id)
        return bool(
            AgentAssignmentCoreService.synthetic_checks_among(agent, candidates)
        )

    @staticmethod
    def synthetic_checks_among(agent: Agent, candidates: Sequence[Check]) -> set[UUID]:
        """Of `candidates` (`placement_candidates`), the synthetic checks
        `agent`, as it stands in the session, is placed to run."""
        return {
            check.id
            for check in candidates
            if check.check_type == SYNTHETIC
            and (
                check.agent_id == agent.id
                if check.assignment_mode == AssignmentMode.MANUAL
                else AgentAssignmentCoreService.agent_matches_selector(
                    agent, check.agent_selector
                )
            )
        }

    @staticmethod
    @spanned()
    async def get_checks_for_agent(
        db: AsyncSession,
        agent: Agent,
    ) -> list[Check]:
        """
        Get all checks that should run on a specific agent.

        Implements the assignment logic for manual/replicate/distribute modes:
        a distributed check goes to its `distribute_owner` alone.

        Args:
            db: Database session
            agent: The agent requesting checks

        Returns:
            List of checks this agent should run
        """
        checks_to_run = await AgentAssignmentCoreService._checks_for_agent(
            db, agent, owned_only=True
        )
        logger.debug(
            "Agent assigned checks (manual + replicate + distribute)",
            extra={
                "agent_name": agent.agent_name,
                "agent_id": str(agent.id),
                "check_count": len(checks_to_run),
            },
        )
        return checks_to_run

    @staticmethod
    @spanned()
    async def get_reportable_checks(db: AsyncSession, agent: Agent) -> list[Check]:
        """The checks `agent` may post results and artifacts for.

        Its `get_checks_for_agent` checks, plus every distributed check whose
        pool it is in. A distributed check moves between the agents of its pool
        as they go offline and come back, and a result is measured before it
        reaches the server: the owner's results buffered through an outage, or
        the stand-in's last batch, arrive after the check has moved. Each of
        those agents is one the check may run on, so its results are the
        check's results.
        """
        return await AgentAssignmentCoreService._checks_for_agent(
            db, agent, owned_only=False
        )

    @staticmethod
    @spanned()
    async def _checks_for_agent(
        db: AsyncSession, agent: Agent, *, owned_only: bool
    ) -> list[Check]:
        checks_to_run = []

        all_checks = await CheckCRUD.list_assignment_candidates(db, agent.id)

        # Distribute-mode checks each need the pool of agents matching their
        # selector. The pool is the ACTIVE agents only: a pending registration
        # (anyone with the shared registration key can make one), or a paused,
        # disabled or rejected agent, may not run checks, so it must never win
        # one. That set is the same table read every time (filtering is pure
        # Python), so it is read once here rather than per check.
        active_agents: Sequence[Agent] | None = None
        now = utc_now()

        for check in all_checks:
            if owned_only and check.agent_id == agent.id:
                AgentAssignmentCoreService._log_unreadable(check)
            if check.assignment_mode == "manual":
                # MANUAL: Check is assigned to specific agent
                if check.agent_id == agent.id:
                    checks_to_run.append(check)

            elif check.assignment_mode == "replicate":
                # REPLICATE: Check runs on ALL matching agents
                if AgentAssignmentCoreService.agent_matches_selector(
                    agent, check.agent_selector
                ):
                    checks_to_run.append(check)

            # DISTRIBUTE: Check assigned to ONE agent of its pool
            elif check.assignment_mode == "distribute" and (
                AgentAssignmentCoreService.agent_matches_selector(
                    agent, check.agent_selector
                )
            ):
                if active_agents is None:
                    active_agents = await AgentCRUD.list_active(db)
                if not owned_only:
                    pool = AgentAssignmentCoreService.filter_agents_by_selector(
                        active_agents, check.agent_selector
                    )
                    if any(member.id == agent.id for member in pool):
                        checks_to_run.append(check)
                    continue
                pool = AgentAssignmentCoreService.runners(check, active_agents)
                owner = AgentAssignmentCoreService.distribute_owner(check, pool, now)
                if owner and owner.id == agent.id:
                    checks_to_run.append(check)

        return checks_to_run

    @staticmethod
    @spanned()
    async def config_version(
        db: AsyncSession, agent: Agent, checks: Sequence[Check] | None = None
    ) -> str:
        """The version of `agent`'s check list, sent on every heartbeat, and with the
        list itself, of the `checks` read for it (`get_checks_for_agent`).

        The agent fetches its checks again whenever this changes, so it covers
        an edit to any check it runs, whichever agent owns it (each check's
        `updated_at`), a distributed check moving to or from it, and a reload
        asked of it (`checks_updated_at`). An empty list has a version too, so
        a check moving to an agent that had none changes it. It reads nothing
        but the checks it lists, and, when one of them refers to a stored secret, what
        decides whether this agent may have any: a script placed on it, perhaps by
        another agent's check, and a key a person was shown.
        """
        if checks is None:
            checks = await AgentAssignmentCoreService.get_checks_for_agent(db, agent)
        stamp = agent.checks_updated_at.isoformat() if agent.checks_updated_at else ""
        served = ",".join(
            sorted(f"{check.id}@{check.updated_at.isoformat()}" for check in checks)
        )
        if any(FEATURE_SECRETS in check.needed_features for check in checks):
            candidates = await CheckCRUD.list_assignment_candidates(db, agent.id)
            scripts = AgentAssignmentCoreService.synthetic_checks_among(
                agent, candidates
            )
            served += f"|{bool(scripts)}|{agent.api_key_shown_at is None}"
        return hashlib.sha256(f"{stamp}|{served}".encode()).hexdigest()[:32]

    @staticmethod
    def _placed_on(
        check: Check, active_agents: Sequence[Agent], now: datetime
    ) -> list[Agent]:
        """The agents of `active_agents` that run a check placed by selector: its
        `runners` for a replicated one, its owner for a distributed one."""
        pool = AgentAssignmentCoreService.runners(check, active_agents)
        if check.assignment_mode == AssignmentMode.REPLICATE:
            return pool
        owner = AgentAssignmentCoreService.distribute_owner(check, pool, now)
        return [owner] if owner else []

    @staticmethod
    @spanned()
    async def agents_running(db: AsyncSession, check: Check) -> list[UUID]:
        """The agents that currently run `check`, by the rules of
        `get_checks_for_agent`: its own agent for a manual check, its `runners`
        for a replicated one, and its owner for a distributed one."""
        if check.assignment_mode == AssignmentMode.MANUAL:
            return [check.agent_id]
        active_agents = await AgentCRUD.list_active_unloaded(db)
        return [
            agent.id
            for agent in AgentAssignmentCoreService._placed_on(
                check, active_agents, utc_now()
            )
        ]

    @staticmethod
    @spanned(ids=("agent_id",))
    async def count_owned_run_elsewhere(db: AsyncSession, agent_id: UUID) -> int:
        """How many of the checks `agent_id` owns another agent runs now, by the
        rules of `agents_running`: deleting the agent deletes them, so they stop
        there too. Two reads, whatever the number of checks."""
        checks = await CheckCRUD.list_placed_owned_by(db, agent_id)
        if not checks:
            return 0
        active_agents = await AgentCRUD.list_active_unloaded(db)
        now = utc_now()
        # post-db-filter: who runs a check is worked out in core, from its selector
        return sum(
            any(
                agent.id != agent_id
                for agent in AgentAssignmentCoreService._placed_on(
                    check, active_agents, now
                )
            )
            for check in checks
        )

    @staticmethod
    @spanned()
    async def count_checks_selecting(
        db: AsyncSession, agents: Sequence[Agent]
    ) -> dict[UUID, int]:
        """How many enabled replicate and distribute checks select each of
        `agents` by its name or tags, by agent id: what approving a pending one
        lets it run (a distribute check when its turn comes). One read however
        many agents, none for none; a selector many checks share is matched
        once an agent."""
        if not agents:
            return {}
        selectors: dict[str, tuple[dict[str, Any] | None, int]] = {}
        for selector in await CheckCRUD.list_enabled_selectors(db):
            key = json.dumps(selector, sort_keys=True)
            selectors[key] = (selector, selectors.get(key, (None, 0))[1] + 1)
        return {
            agent.id: sum(
                count
                for selector, count in selectors.values()
                if AgentAssignmentCoreService.agent_matches_selector(agent, selector)
            )
            for agent in agents
        }

    @staticmethod
    @spanned()
    async def placement(
        db: AsyncSession, check_ids: Collection[UUID] | None = None
    ) -> Placement:
        """The agents that currently run each check placed by a selector (each
        of `check_ids`, when given), as `agents_running` tells of one, and the
        others of a distribute check's pool: what a check's health is read by. Three statements at most, however many
        checks; a selector many checks share is matched once."""
        placed = await CheckCRUD.list_placed(db, check_ids)
        running = Placement()
        if not placed:
            return running
        active_agents = await AgentCRUD.list_active_unloaded(db)
        if not all(
            can_judge(agent.features, CHECK_FEATURES) for agent in active_agents
        ):
            needed = await CheckCRUD.needed_features_of(
                db, [check.id for check in placed]
            )
            placed = [
                replace(check, needed_features=needed.get(check.id, frozenset()))
                for check in placed
            ]
        now = utc_now()
        online = {agent.id for agent in active_agents if not handed_off(agent, now)}
        pools: dict[str, tuple[list[Agent], list[Agent]]] = {}
        for check in placed:
            key = json.dumps([check.agent_selector, sorted(check.needed_features)])
            if key not in pools:
                pool = AgentAssignmentCoreService.runners(check, active_agents)
                pools[key] = (pool, [a for a in pool if a.id in online] or pool)
            pool, candidates = pools[key]
            if check.assignment_mode == AssignmentMode.REPLICATE:
                running[check.id] = [agent.id for agent in pool]
                continue
            owner = AgentAssignmentCoreService.get_assigned_agent_for_check(
                check, candidates
            )
            running[check.id] = [owner.id] if owner else []
            running.stand_ins[check.id] = [a.id for a in pool if a is not owner]
        return running

    @staticmethod
    @spanned()
    async def assigned_agents_by_check(
        db: AsyncSession,
    ) -> list[tuple[Check, list[Agent], list[Agent]]]:
        """Every enabled check with the active agents that are to run it, and
        the active agents it may run on.

        The same rules as `get_checks_for_agent`, read the other way round and
        limited to active agents: a check whose agents are all pending, paused,
        disabled or rejected has empty lists, since nothing is to run it. The
        second list is every agent its selector matches: a distributed check's
        whole pool, its owner among them, and any agent too old to judge it, so an
        agent's own outage and return are told whatever version it comes back on.
        """
        checks = await CheckCRUD.list_enabled(db)
        active_agents = await AgentCRUD.list_active(db)
        by_id = {agent.id: agent for agent in active_agents}
        now = utc_now()

        assigned: list[tuple[Check, list[Agent], list[Agent]]] = []
        for check in checks:
            agents: list[Agent] = []
            pool: list[Agent] = []
            AgentAssignmentCoreService._log_unreadable(check)
            if check.assignment_mode == "manual":
                owner = by_id.get(check.agent_id)
                agents = [owner] if owner else []
                pool = agents
            elif check.assignment_mode == "replicate":
                agents = AgentAssignmentCoreService.runners(check, active_agents)
                pool = list(
                    AgentAssignmentCoreService.filter_agents_by_selector(
                        active_agents, check.agent_selector
                    )
                )
            elif check.assignment_mode == "distribute":
                pool = list(
                    AgentAssignmentCoreService.filter_agents_by_selector(
                        active_agents, check.agent_selector
                    )
                )
                chosen = AgentAssignmentCoreService.distribute_owner(
                    check, AgentAssignmentCoreService.runners(check, pool), now
                )
                agents = [chosen] if chosen else []
            assigned.append((check, agents, pool))
        return assigned
