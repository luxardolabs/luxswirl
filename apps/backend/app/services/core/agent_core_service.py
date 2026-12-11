"""
Agent service - business logic for agent operations.
"""

import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_key import new_agent_key
from app.core.bcrypt_secret import bcrypt_hash_threaded
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    AuthenticationException,
    AuthorizationException,
    CheckBusyException,
    DuplicateResourceException,
    RecoverySecretRefusedException,
    ValidationException,
)
from app.core.liveness import agent_live
from app.core.rate_limit import CredentialAttempt
from app.core.recovery_secret import recovery_secret_digest, recovery_secret_matches
from app.core.synthetic_guard import require_admin_actor
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.job_crud import JobCRUD
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.enum_model import AgentApprovalStatus
from app.schemas.agent_schema import (
    AgentCreate,
    AgentHeartbeat,
    AgentHeartbeatResponse,
    AgentMetricSample,
    AgentOption,
    AgentResponse,
    AgentUpdate,
    PendingAgent,
)
from app.schemas.base_schema import storable_tags
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent")


# The statuses each operator action moves an agent from. Restore is the only
# way out of archived, so no other action takes an archived agent.
_APPROVABLE = (AgentApprovalStatus.PENDING, AgentApprovalStatus.REJECTED)
_DISABLEABLE = (AgentApprovalStatus.ACTIVE, AgentApprovalStatus.PAUSED)
_ARCHIVABLE = (
    AgentApprovalStatus.ACTIVE,
    AgentApprovalStatus.PAUSED,
    AgentApprovalStatus.DISABLED,
)


async def _fail_open_jobs(
    db: AsyncSession, agent_id: UUID, *, pending_too: bool = False
) -> None:
    """Fail the jobs `agent_id` was handed or runs (and with `pending_too`
    those waiting for it), in the transaction that holds it out: an agent
    held out runs none of them (`app/agent/admission.py`), and only the
    server can close them, since it hears nothing more from the agent."""
    failed = await JobCRUD.fail_open_for_agents(db, [agent_id], pending_too=pending_too)
    if failed:
        logger.info(
            "Failed the jobs of an agent held out",
            extra={"agent_id": str(agent_id), "job_count": failed},
        )


def _require_status(
    agent: Agent, allowed: tuple[AgentApprovalStatus, ...], verb: str
) -> None:
    """Refuse the action unless the agent is in one of the `allowed` statuses."""
    if agent.approval_status not in allowed:
        raise ValidationException(
            f"An agent can be {verb} only when "
            f"{' or '.join(str(status) for status in allowed)}; "
            f"this one is {agent.approval_status}"
        )


class AgentCoreService:
    """Service for agent operations."""

    @staticmethod
    def to_response(agent: Agent) -> AgentResponse:
        """
        Convert Agent model to AgentResponse schema.

        This helper method encapsulates the logic for building an AgentResponse
        from an Agent model, including computed fields like check_count.

        Args:
            agent: Agent model instance

        Returns:
            AgentResponse schema
        """
        check_count = len(agent.checks) if agent.checks else 0

        return AgentResponse(
            id=agent.id,
            agent_name=agent.agent_name,
            agent_run_id=agent.agent_run_id,
            hostname=agent.hostname,
            ip_address=agent.ip_address,
            version=agent.version,
            tags=agent.tags,
            first_seen=agent.first_seen,
            last_seen=agent.last_seen,
            approval_status=agent.approval_status,
            api_key_created_at=agent.api_key_created_at,
            # The hash never leaves the core service — only whether one exists.
            has_api_key=bool(agent.api_key_hash),
            heartbeat_interval=agent.heartbeat_interval,
            check_sync_interval=agent.check_sync_interval,
            max_concurrent_checks=agent.max_concurrent_checks,
            log_level=agent.log_level,
            report_batch_size=agent.report_batch_size,
            report_interval=agent.report_interval,
            report_process_interval=agent.report_process_interval,
            report_max_queue_size=agent.report_max_queue_size,
            report_max_files_per_batch=agent.report_max_files_per_batch,
            report_backpressure_threshold=agent.report_backpressure_threshold,
            watchdog_interval=agent.watchdog_interval,
            watchdog_stall_threshold=agent.watchdog_stall_threshold,
            queue_depth=agent.queue_depth,
            checks_executed_total=agent.checks_executed_total,
            stored_reports_count=agent.stored_reports_count,
            stored_reports_oldest_timestamp=agent.stored_reports_oldest_timestamp,
            dead_letter_count=agent.dead_letter_count,
            clock_ahead_seconds=agent.clock_ahead_seconds,
            clock_ahead_at=agent.clock_ahead_at,
            future_refused_count=agent.future_refused_count,
            future_refused_since=agent.future_refused_since,
            last_future_refusal_at=agent.last_future_refusal_at,
            status_reason=agent.status_reason,
            api_key_last_used=agent.api_key_last_used,
            success_rate=agent.success_rate,
            created_at=agent.created_at,
            updated_at=agent.updated_at,
            is_online=agent_live(agent, utc_now()),
            uptime_seconds=agent.uptime_seconds,
            check_count=check_count,
        )

    @staticmethod
    async def get_hostnames_by_ids(
        db: AsyncSession, agent_ids: Sequence[UUID]
    ) -> dict[UUID, str]:
        """
        Resolve many agent hostnames in one query.

        For labelling a page of rows that each name an agent — one round-trip
        instead of one per distinct agent.

        Args:
            db: Database session
            agent_ids: Agent UUIDs to resolve

        Returns:
            agent_id -> hostname, omitting ids that no longer exist
        """
        return await AgentCRUD.get_hostnames_by_ids(db, agent_ids)

    @staticmethod
    async def get_agent(db: AsyncSession, agent_id: UUID) -> AgentResponse:
        """The agent as the web seam holds it — a DTO, not the ORM row.

        Returns AgentResponse rather than AgentInDB because the seam needs the
        computed fields too: check_count, is_online and uptime_seconds. They are
        derived HERE, from the eagerly-loaded row, because `agent.checks` is a
        relationship — a schema that merely declared it would lazy-load outside
        the session and raise MissingGreenlet.

        get_agent_by_id stays ORM; the approve/reject/pause lifecycle methods
        read it and mutate the row they get back. Raises the same
        AgentNotFoundException, so callers keep their error path.
        """
        return AgentCoreService.to_response(
            await AgentCoreService.get_agent_by_id(db, agent_id)
        )

    @staticmethod
    async def get_agent_by_id(db: AsyncSession, agent_id: UUID) -> Agent:
        """
        Get agent by UUID.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Agent instance

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCRUD.get_by_id_with_checks(db, agent_id)

        if not agent:
            raise AgentNotFoundException(str(agent_id))

        return agent

    @staticmethod
    async def require_still_admitted(
        db: AsyncSession, agent_id: UUID, verified_key_hash: str | None
    ) -> None:
        """Judge an agent request again on the agent's row as stored now.

        The route's dependency checked the agent's key (against
        `verified_key_hash`) and status on a row it read unlocked, before the
        request's work; an operator may have revoked or regenerated the key,
        or taken the agent out of active, since. This reads the row FOR KEY
        SHARE (`AgentCRUD.key_share_admission`), which a key change or a
        status change waits for, so what it judges holds to the transaction's
        end. With authentication off only the agent's existence is judged, as
        the key check judges nothing either.

        Raises:
            AgentNotFoundException: The agent was deleted meanwhile.
            AuthenticationException: The key it was checked against is no
                longer the agent's.
            AuthorizationException: The agent is no longer active.
        """
        admission = await AgentCRUD.key_share_admission(db, agent_id)
        if admission is None:
            raise AgentNotFoundException(str(agent_id))
        if not settings.security.auth_enabled:
            return
        approval_status, key_hash = admission
        if key_hash != verified_key_hash:
            logger.warning(
                "Agent key changed while its request was processed: refused",
                extra={"agent_id": str(agent_id)},
            )
            raise AuthenticationException("Invalid agent API key")
        if approval_status != AgentApprovalStatus.ACTIVE:
            logger.warning(
                "Agent left active while its request was processed: refused",
                extra={"agent_id": str(agent_id), "status": str(approval_status)},
            )
            raise AuthorizationException(
                f"Agent is not active. Current status: {approval_status}"
            )

    @staticmethod
    async def resolve_for_assignment(
        db: AsyncSession, agent_id: UUID | None, assignment_mode: str
    ) -> AgentOption:
        """
        Resolve which agent to use for a check, based on assignment mode.

        Encapsulates the assignment-mode business rule:
        - manual: use the specific agent identified by agent_id
        - replicate / distribute: use the first available active agent as
          a placeholder (the check is not really "owned" by any one agent
          and gets fanned out at scheduling time)

        Args:
            db: Database session
            agent_id: Agent UUID string (used in manual mode)
            assignment_mode: "manual", "replicate", or "distribute"

        Returns:
            The agent the check is assigned to (its id is what to persist)

        Raises:
            AgentNotFoundException: If agent not found, or no agents available
                for replicate/distribute modes.
        """
        if assignment_mode == "manual":
            if agent_id is None:
                raise AgentNotFoundException("Agent required for manual assignment")
            return AgentOption.model_validate(
                await AgentCoreService.get_agent_by_id(db, agent_id)
            )

        # replicate / distribute: pick first available agent as placeholder
        agents, _ = await AgentCoreService.list_agents(
            db, limit=1, exclude_pending=True
        )
        if not agents:
            raise AgentNotFoundException("No agents available")
        return AgentOption.model_validate(agents[0])

    @staticmethod
    async def get_agent_by_name(db: AsyncSession, agent_name: str) -> Agent | None:
        """
        Get agent by agent name.

        Args:
            db: Database session
            agent_name: Agent name string

        Returns:
            Agent instance or None if not found
        """
        return await AgentCRUD.get_by_name_with_checks(db, agent_name)

    @staticmethod
    async def recover_agent_key(
        db: AsyncSession,
        agent_id: UUID,
        recovery_secret: str | None,
        attempt: CredentialAttempt,
    ) -> str:
        """Issue an active agent a fresh key, once it proves its recovery secret.

        The caller has already proved the registration key, which every agent
        install shares; the secret, issued to this agent alone at registration,
        is what binds the recovery to it. An unknown agent, an agent registered
        before secrets existed (no hash), a missing secret and a wrong one are
        all refused the same way, after the same digest comparison.

        `attempt` is this recovery's check against its address's budget: a
        refused secret is counted, unless the agent is known and has no secret
        on record, and nothing else is, so an agent recovering with the right
        credentials never spends the budget.

        Raises:
            RecoverySecretRefusedException: If the agent and secret do not
                match (marked, so the agent registers again)
            AuthorizationException: If the agent is not active
        """
        refused = False
        try:
            # Locked to the end of the transaction, so a revoke never commits
            # between this check of the secret and the key it issues: the
            # revoke waits, then clears that key too.
            await AgentCRUD.lock(db, agent_id)
            agent = await AgentCRUD.get_by_id_with_checks(db, agent_id)
            stored = agent.recovery_secret_hash if agent is not None else None
            if agent is None or not recovery_secret_matches(stored, recovery_secret):
                # A known agent with no secret on record (a revoke voided it,
                # or it registered before secrets) has nothing left to guess:
                # its refusal spends no budget, so revoking a fleet behind one
                # address never locks that address's recoveries out.
                refused = agent is None or stored is not None
                logger.warning(
                    "SECURITY AUDIT: Agent key recovery refused",
                    extra={
                        "event": "agent_key_recovery_refused",
                        "agent_id": str(agent_id),
                        "agent_known": agent is not None,
                        "secret_presented": bool(recovery_secret),
                        "secret_on_record": bool(stored),
                    },
                )
                raise RecoverySecretRefusedException(
                    "Invalid agent recovery credentials"
                )
            if agent.approval_status != "active":
                logger.warning(
                    "SECURITY AUDIT: Agent key recovery refused",
                    extra={
                        "event": "agent_key_recovery_refused",
                        "agent_id": str(agent_id),
                        "approval_status": agent.approval_status,
                    },
                )
                raise AuthorizationException(
                    "Agent must be active to recover key. "
                    f"Current status: {agent.approval_status}"
                )
            _, new_key = await AgentCoreService.regenerate_agent_key(db, agent_id)
        finally:
            attempt.settle(refused=refused)
        logger.warning(
            "SECURITY AUDIT: Agent key recovered",
            extra={"event": "agent_key_recovered", "agent_id": str(agent_id)},
        )
        return new_key

    @staticmethod
    async def update_agent_response(
        db: AsyncSession, agent_id: UUID, data: AgentUpdate, *, actor_is_admin: bool
    ) -> AgentResponse:
        """Update an agent and return it in its API shape."""
        return AgentCoreService.to_response(
            await AgentCoreService.update_agent(
                db, agent_id, data, actor_is_admin=actor_is_admin
            )
        )

    @staticmethod
    async def list_agent_options(db: AsyncSession) -> list[AgentOption]:
        """Every admitted agent as a picker option (pending and rejected excluded)."""
        agents, _ = await AgentCoreService.list_agents(
            db, limit=1000, exclude_pending=True
        )
        return [AgentOption.model_validate(agent) for agent in agents]

    @staticmethod
    async def list_agent_tags(db: AsyncSession) -> list[str]:
        """The distinct tags carried by admitted agents, sorted."""
        agents, _ = await AgentCoreService.list_agents(
            db, limit=1000, exclude_pending=True
        )
        # post-db-filter: the tag list is aggregated across rows
        return sorted(
            {tag.strip() for agent in agents for tag in agent.tags or [] if tag.strip()}
        )

    @staticmethod
    async def list_agent_responses(
        db: AsyncSession,
        *,
        active_only: bool = False,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
        exclude_pending: bool = False,
        archived: bool = False,
    ) -> tuple[list[AgentResponse], int]:
        """A page of agents in their API shape, and the total that match."""
        agents, total = await AgentCoreService.list_agents(
            db,
            active_only=active_only,
            search=search,
            offset=offset,
            limit=limit,
            exclude_pending=exclude_pending,
            archived=archived,
        )
        return [AgentCoreService.to_response(agent) for agent in agents], total

    @staticmethod
    async def create_agent(db: AsyncSession, data: AgentCreate) -> Agent:
        """
        Create a new agent.

        Args:
            db: Database session
            data: Agent creation data

        Returns:
            Created agent

        Raises:
            DuplicateResourceException: If agent_name already exists
        """
        # Explicit creation requires a name (registration sets it later on approval).
        if data.agent_name is None:
            raise ValidationException("agent_name is required to create an agent")

        # Check if agent already exists
        existing = await AgentCoreService.get_agent_by_name(db, data.agent_name)
        if existing:
            raise DuplicateResourceException(
                f"Agent with name '{data.agent_name}' already exists"
            )

        # Create new agent
        agent = Agent(
            agent_name=data.agent_name,
            agent_run_id=data.agent_run_id,
            hostname=data.hostname,
            ip_address=data.ip_address,
            version=data.version,
            tags=data.tags,
            first_seen=utc_now(),
            last_seen=utc_now(),
        )

        agent = await AgentCRUD.add_agent(db, agent)

        logger.info(
            "Created agent",
            extra={"agent_name": agent.agent_name, "agent_id": str(agent.id)},
        )
        return agent

    @staticmethod
    async def register_agent(
        db: AsyncSession,
        hostname: str,
        ip_address: str | None = None,
        version: str | None = None,
        tags: list[str] | None = None,
    ) -> tuple[AgentOption, str]:
        """
        Register a new agent with pending approval status.

        This is used during agent self-registration process. Agent is created
        with approval_status='pending' and no agent_name. Admin must approve
        the agent before it can operate.

        The agent is issued a random recovery secret, kept only as its digest:
        key recovery needs it, so the shared registration key alone can never
        mint a key for an agent.

        Args:
            db: Database session
            hostname: Agent hostname
            ip_address: Agent IP address
            version: Agent version
            tags: Agent tags

        Returns:
            Created agent with pending status, and its plaintext recovery
            secret (returned once; not stored)
        """
        recovery_secret = f"luxswirl_rs_{secrets.token_hex(32)}"
        agent = Agent(
            agent_name=None,  # Will be set during approval
            hostname=hostname,
            ip_address=ip_address,
            version=version,
            tags=tags or None,
            approval_status="pending",
            first_seen=utc_now(),
            last_seen=utc_now(),
            recovery_secret_hash=recovery_secret_digest(recovery_secret),
        )

        agent = await AgentCRUD.add_agent(db, agent)

        logger.info(
            "Agent registered",
            extra={
                "agent_id": str(agent.id),
                "hostname": hostname,
                "ip_address": ip_address,
            },
        )
        return AgentOption.model_validate(agent), recovery_secret

    @staticmethod
    async def update_agent(
        db: AsyncSession, agent_id: UUID, data: AgentUpdate, *, actor_is_admin: bool
    ) -> Agent:
        """
        Update an agent.

        Args:
            db: Database session
            agent_id: Agent UUID
            data: Update data

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
            DuplicateResourceException: If another agent already has the new name
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        if not agent:
            raise AgentNotFoundException(str(agent_id))

        # Update fields
        update_data = data.model_dump(exclude_unset=True)
        new_name = update_data.get("agent_name")
        if new_name is not None and new_name != agent.agent_name:
            taken = await AgentCoreService.get_agent_by_name(db, new_name)
            if taken is not None and taken.id != agent.id:
                raise DuplicateResourceException(
                    f"Agent with name '{new_name}' already exists"
                )
        # A new name or new tags can move a synthetic check placed by
        # selector: judged and applied under the placement lock.
        agent = await AgentAssignmentCoreService.apply_agent_change(
            db, agent, update_data, actor_is_admin=actor_is_admin
        )

        agent.updated_at = utc_now()

        agent = await AgentCRUD.save_and_reload_agent(db, agent)

        logger.info(
            "Updated agent",
            extra={"agent_name": agent.agent_name, "agent_id": str(agent.id)},
        )
        return agent

    @staticmethod
    async def list_agents(
        db: AsyncSession,
        active_only: bool = False,
        active_window_minutes: int = 10,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
        exclude_pending: bool = False,
        archived: bool = False,
    ) -> tuple[Sequence[Agent], int]:
        """
        List agents with pagination; archived agents only when `archived`.

        Args:
            db: Database session
            active_only: Only return active agents
            active_window_minutes: Minutes to consider agent active
            search: Search in agent_name, hostname, or ip_address (case-insensitive)
            offset: Pagination offset
            limit: Pagination limit
            exclude_pending: Exclude agents with pending/rejected approval status
            archived: List only archived agents (otherwise they are left out)

        Returns:
            Tuple of (agents list, total count)
        """
        return await AgentCRUD.list_filtered_paginated(
            db,
            active_only=active_only,
            active_window_minutes=active_window_minutes,
            search=search,
            exclude_pending=exclude_pending,
            archived=archived,
            skip=offset,
            limit=limit,
        )

    @staticmethod
    async def get_pending_count(db: AsyncSession) -> int:
        """
        Get count of agents with pending approval status.

        Args:
            db: Database session

        Returns:
            Count of pending agents
        """
        return await AgentCRUD.count_pending(db)

    @staticmethod
    async def update_from_heartbeat(
        db: AsyncSession, agent_id: UUID, heartbeat: AgentHeartbeat
    ) -> Agent:
        """
        Update agent from heartbeat data and record metrics.

        Both are stamped with the server's clock at receipt, never the
        heartbeat's own timestamp: an agent with a skewed (or hostile) clock
        could otherwise pin itself online, or its latest metric, in the future.

        Args:
            db: Database session
            agent_id: Agent UUID
            heartbeat: Heartbeat payload

        Returns:
            Updated agent
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        if not agent:
            raise AgentNotFoundException(str(agent_id))

        received_at = utc_now()
        AgentCoreService._apply_heartbeat(agent, heartbeat, received_at)
        await AgentCRUD.save_agent(db, agent)

        metric = AgentCoreService._heartbeat_metric(agent, heartbeat, received_at)
        await AgentCRUD.add_metric(db, metric)

        # Update Prometheus metrics in-memory (instant update on ingestion)

        try:
            MetricsCollectorCoreService.update_agent_status(agent)
            MetricsCollectorCoreService.update_agent_metrics(metric, agent)
        # swallowed-exceptions: metrics are downstream of ingestion — a
        # Prometheus update must not reject the agent's heartbeat.
        except Exception:
            logger.exception("Error updating Prometheus metrics")

        logger.info(
            "Updated agent from heartbeat",
            extra={
                "agent_name": agent.agent_name,
                "agent_id": str(agent.id),
                "status": heartbeat.status,
                "checks_total": heartbeat.checks_total,
            },
        )

        return agent

    @staticmethod
    def _apply_heartbeat(
        agent: Agent, heartbeat: AgentHeartbeat, received_at: datetime
    ) -> None:
        """Copy what a heartbeat reports about the agent onto its row.

        Identity fields (hostname, ip, version) change only when the heartbeat
        sends a value; health fields always take the latest report.

        Tags decide which replicate and distribute checks an agent is handed
        (and may report on), so they are admin-managed: the agent's declared
        tags are taken only while it is pending, as the suggestion an admin
        sees when approving. From approval on, only an admin changes them.
        """
        # Liveness: the heartbeat is the only writer of last_seen and the run
        # id. last_seen is when the server heard from the agent, not the time
        # the agent claims to have sent it.
        agent.last_seen = received_at
        if heartbeat.agent_run_id:
            agent.agent_run_id = str(heartbeat.agent_run_id)

        # Update agent fields from heartbeat
        if heartbeat.hostname:
            agent.hostname = heartbeat.hostname
        if heartbeat.ip_address:
            agent.ip_address = heartbeat.ip_address
        if heartbeat.version:
            agent.version = heartbeat.version
        if heartbeat.tags and agent.approval_status == AgentApprovalStatus.PENDING:
            tags = storable_tags(heartbeat.tags)
            if tags is None:
                logger.warning(
                    "Declared tags not stored: over the tag limits",
                    extra={"agent_id": str(agent.id), "tag_count": len(heartbeat.tags)},
                )
            else:
                agent.tags = tags

        # Update health fields
        agent.status = heartbeat.status
        agent.uptime_seconds = heartbeat.uptime_seconds
        agent.checks_total = heartbeat.checks_total
        agent.checks_active = heartbeat.checks_active
        agent.checks_executed_total = heartbeat.checks_executed_count
        agent.checks_succeeded_total = heartbeat.checks_succeeded_count
        agent.checks_failed_total = heartbeat.checks_failed_count
        agent.cpu_percent = heartbeat.cpu_percent
        agent.memory_mb = heartbeat.memory_mb
        agent.queue_depth = heartbeat.queue_depth
        agent.last_error = heartbeat.last_error_message
        agent.server_unreachable_count = heartbeat.server_unreachable_count
        agent.stored_reports_count = heartbeat.stored_reports_count
        agent.stored_reports_oldest_timestamp = (
            heartbeat.stored_reports_oldest_timestamp
        )
        agent.dead_letter_count = heartbeat.dead_letter_count

        # Update resource monitoring fields
        agent.open_file_descriptors = heartbeat.open_file_descriptors
        agent.fd_limit_soft = heartbeat.fd_limit_soft
        agent.fd_usage_percent = heartbeat.fd_usage_percent
        agent.subprocess_count = heartbeat.subprocess_count

    @staticmethod
    def _heartbeat_metric(
        agent: Agent, heartbeat: AgentHeartbeat, received_at: datetime
    ) -> AgentMetric:
        """The heartbeat as an AgentMetric row, for time-series storage."""
        return AgentMetric(
            agent_id=agent.id,
            timestamp=received_at,
            cpu_percent=heartbeat.cpu_percent,
            memory_mb=heartbeat.memory_mb,
            queue_depth=heartbeat.queue_depth,
            queue_max_size=heartbeat.queue_max_size,
            checks_executed=heartbeat.checks_executed_count,
            checks_succeeded=heartbeat.checks_succeeded_count,
            checks_failed=heartbeat.checks_failed_count,
            status=heartbeat.status,
            errors_count=heartbeat.errors_since_last_heartbeat,
            warnings_count=heartbeat.warnings_since_last_heartbeat,
            last_error=heartbeat.last_error_message,
            # Resource monitoring
            open_file_descriptors=heartbeat.open_file_descriptors,
            fd_limit_soft=heartbeat.fd_limit_soft,
            fd_usage_percent=heartbeat.fd_usage_percent,
            subprocess_count=heartbeat.subprocess_count,
        )

    @staticmethod
    async def process_heartbeat(
        db: AsyncSession,
        agent_id: UUID,
        heartbeat: AgentHeartbeat,
        *,
        using_agent_key: bool,
        verified_key_hash: str | None,
        verified_secret_hash: str | None,
    ) -> AgentHeartbeatResponse:
        """Apply heartbeat update and build the response payload.

        Caller handles HTTP-layer auth and passes ``using_agent_key``: whether
        the agent's own key authenticated the heartbeat (checked against
        ``verified_key_hash``, which must still be the agent's), rather than a
        pending credential (its recovery secret, checked against
        ``verified_secret_hash``).

        What the credential was checked against is judged again once the row
        is locked, since an operator may have changed the agent meanwhile: a
        key changed since is answered as refused (`agent_key_accepted`
        false); an agent no longer active is refused as its key check would
        refuse it now; a recovery secret voided since (a revoke) is refused
        as the secret check would refuse it now.

        Raises:
            AuthorizationException: The key was checked while the agent was
                active, and it is not any more.
            RecoverySecretRefusedException: The recovery secret was checked,
                and a revoke voided it since.

        The heartbeat is applied (identity, liveness, health, a metric row)
        when the agent's own key sent it, or when the agent is pending and has
        no key of its own (the pending credential is all it holds). Any other
        pending-credential heartbeat writes nothing: it only reads the status
        back, which is how an approved agent that has not stored its key yet
        learns to recover it, and an agent that holds a key is never rewritten
        without it. Jobs go only to the agent's own key.
        """
        # Locked, so the pending check below and an approval of the same agent
        # never interleave: the tags a pending agent suggests land either before
        # approval judges them, or not at all. FOR NO KEY UPDATE, so a write of
        # the agent's checks (FOR KEY SHARE on this row) never holds it up.
        await AgentCRUD.lock_without_key(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        if using_agent_key and agent.api_key_hash != verified_key_hash:
            # The key was revoked or regenerated after it was checked: this
            # heartbeat is answered as one whose key is refused.
            logger.info(
                "Agent key changed while its heartbeat was checked: not applied",
                extra={"agent_id": str(agent.id)},
            )
            using_agent_key = False
        if (
            settings.security.auth_enabled
            and using_agent_key
            and agent.approval_status != AgentApprovalStatus.ACTIVE
        ):
            # Disabled, paused or archived after its key was checked (with
            # authentication off the key check judges no status either).
            raise AuthorizationException(
                f"Agent is not active. Current status: {agent.approval_status}"
            )
        if (
            verified_secret_hash is not None
            and agent.recovery_secret_hash != verified_secret_hash
        ):
            # Revoked after its recovery secret was checked: the secret is void.
            raise RecoverySecretRefusedException("Invalid agent recovery secret")
        if using_agent_key or (
            agent.approval_status == AgentApprovalStatus.PENDING
            and not agent.api_key_hash
        ):
            agent = await AgentCoreService.update_from_heartbeat(
                db, agent_id, heartbeat
            )
        else:
            logger.info(
                "Pending-credential heartbeat for an agent that is not pending "
                "or holds a key: status returned, nothing applied",
                extra={"agent_id": str(agent.id)},
            )

        config_version = await AgentAssignmentCoreService.config_version(db, agent)
        heartbeat_interval = (
            agent.heartbeat_interval or settings.server.default_heartbeat_interval
        )
        check_sync_interval = (
            agent.check_sync_interval or settings.server.default_check_sync_interval
        )

        jobs_list: list[dict[str, Any]] = []
        message: str | None = None
        if using_agent_key:
            jobs_list = await JobCoreService.get_jobs_for_dispatch(db, agent.id)
        elif agent.approval_status == "active" and agent.api_key_hash:
            message = (
                "Agent approved - retrieve your agent-specific key via "
                "/recover-key endpoint to receive jobs"
            )

        return AgentHeartbeatResponse(
            status="ok",
            config_version=config_version,
            heartbeat_interval=heartbeat_interval,
            check_sync_interval=check_sync_interval,
            message=message,
            agent_key_accepted=using_agent_key,
            jobs=jobs_list,
            approval_status=agent.approval_status,
            report_interval=agent.report_interval,
            report_batch_size=agent.report_batch_size,
            report_max_files_per_batch=agent.report_max_files_per_batch,
            report_process_interval=agent.report_process_interval,
            report_max_queue_size=agent.report_max_queue_size,
            report_backpressure_threshold=agent.report_backpressure_threshold,
            max_concurrent_checks=agent.max_concurrent_checks,
            watchdog_interval=agent.watchdog_interval,
            watchdog_stall_threshold=agent.watchdog_stall_threshold,
            log_level=agent.log_level,
            block_private_networks=(
                await SettingsCoreService.get_network_protection(db)
            ).block_private_networks,
        )

    @staticmethod
    async def require_may_delete(
        db: AsyncSession, agent_id: UUID, *, actor_is_admin: bool
    ) -> None:
        """Refuse a non-admin the delete of an agent that owns synthetic checks
        (they cascade with it, and removing one is an admin's).

        Raises:
            AuthorizationException: the agent owns synthetic checks and the
                actor is not an admin.
        """
        if actor_is_admin:
            return
        if await CheckCRUD.agent_has_synthetic(db, agent_id):
            require_admin_actor(actor_is_admin=actor_is_admin)

    @staticmethod
    async def delete_agent(
        db: AsyncSession, agent_id: UUID, *, actor_is_admin: bool
    ) -> None:
        """
        Delete an agent (and cascade delete checks and results).

        Args:
            db: Database session
            agent_id: Agent UUID
            actor_is_admin: Whether the actor is an admin; only an admin
                deletes an agent that owns synthetic checks

        Raises:
            AgentNotFoundException: If agent not found
            AuthorizationException: See `require_may_delete`
        """
        # A writer of its checks that holds their names (an import, a bulk
        # create) is waited for first, so the checks it makes are judged; and
        # under the agent's synthetic guard, no check is being made synthetic
        # on it while the delete judges what its cascade removes.
        # An admin's delete of an agent owning a synthetic check placed by
        # selector holds the placement lock first, before anything else.
        if (
            actor_is_admin
            and await CheckCRUD.any_placed_by_selector(db, agent_id=agent_id)
            and not await CheckCRUD.hold_placement(db)
        ):
            raise CheckBusyException()
        # One agent delete at a time, after the placement lock and before any
        # other: two whose agents' checks depend on each other's would cross.
        if not await CheckCRUD.hold_agent_deletes(db):
            raise CheckBusyException()
        if not await CheckCRUD.hold_names(db, agent_id):
            raise CheckBusyException()
        if not await CheckCRUD.hold_synthetic_guard(db, {agent_id}):
            raise CheckBusyException()
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        await AgentCoreService.require_may_delete(
            db, agent_id, actor_is_admin=actor_is_admin
        )

        # Its checks locked in id order first, as a report locks them: the cascade
        # below removes them in the ORM's dependency order.
        await CheckCRUD.lock_for_delete(db, agent_id=agent_id)
        # Judged again on the held checks: one placed by selector since the
        # first read, with the placement lock not held, is answered busy.
        if not await CheckCRUD.holds_placement(
            db
        ) and await CheckCRUD.any_placed_by_selector(db, agent_id=agent_id):
            raise CheckBusyException()
        # Its row before its jobs, as a result, a start or a dispatch take
        # them: the delete never waits on one in a cycle.
        await AgentCRUD.lock(db, agent.id)
        await _fail_open_jobs(db, agent.id, pending_too=True)
        await AgentCRUD.delete_agent(db, agent)

        logger.info(
            "Deleted agent",
            extra={"agent_name": agent.agent_name, "agent_id": str(agent_id)},
        )

    @staticmethod
    async def can_recover_key(db: AsyncSession, agent_id: UUID) -> bool:
        """Whether the agent's install can fetch a key the server issues it
        now: only an active agent holding a recovery secret the server still
        has on record (a revoke voids it; an agent registered before secrets
        has none; recover-key refuses an agent that is not active).

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        return (
            bool(agent.recovery_secret_hash)
            and agent.approval_status == AgentApprovalStatus.ACTIVE
        )

    @staticmethod
    async def generate_agent_key(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[AgentOption, str]:
        """
        Generate initial API key for agent (if none exists).

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Tuple of (agent, plaintext_key)

        Raises:
            AgentNotFoundException: If agent not found
            ValueError: If agent already has a key
        """

        # Raises AgentNotFoundException for an unknown agent.
        await AgentCoreService.get_agent_by_id(db, agent_id)

        new_key = new_agent_key()
        key_hash = await bcrypt_hash_threaded(new_key)

        # Claimed in one statement that only matches an agent with no key, so two
        # concurrent requests cannot both issue one (the loser's key would be dead).
        agent = await AgentCRUD.claim_initial_api_key(db, agent_id, key_hash, utc_now())
        if agent is None:
            raise ValueError("Agent already has an API key. Use regenerate instead.")
        logger.info(
            "Generated initial API key for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent), new_key

    @staticmethod
    async def regenerate_agent_key(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[AgentOption, str]:
        """
        Regenerate API key for agent (revokes old key).

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Tuple of (agent, plaintext_key)

        Raises:
            AgentNotFoundException: If agent not found
        """

        # Locked and read as stored now, so a revoke committed meanwhile is
        # never written over with this session's older copy of the row.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        # Generate new key
        new_key = new_agent_key()
        key_hash = await bcrypt_hash_threaded(new_key)

        # Revoke old key and set new one
        agent.api_key_hash = key_hash
        agent.api_key_created_at = utc_now()
        agent.api_key_last_used = None  # Reset last used

        await _fail_open_jobs(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info(
            "Regenerated API key for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent), new_key

    @staticmethod
    async def revoke_agent_key(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Revoke the agent's API key and its recovery secret (clears both hashes).

        Unlike a regenerate, which leaves the secret so the agent recovers its
        new key by itself, a revoke ends this install: with no secret on
        record neither a heartbeat nor recover-key accepts the one it holds
        (or any copy of it), so it must register again for an operator to
        approve. The void is recorded (`recovery_secret_voided_at`): a pending
        agent revoked this way is spoken for by no credential.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        # Locked: a key recovery in flight finishes first, and its key is
        # cleared here with the rest.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        # Clear the key and the secret that would recover another
        agent.api_key_hash = None
        agent.api_key_created_at = None
        agent.api_key_last_used = None
        agent.recovery_secret_hash = None
        # Recorded: the row shows its secret was voided, not never issued.
        if agent.recovery_secret_voided_at is None:
            agent.recovery_secret_voided_at = utc_now()

        # The install registers again as a new agent, so nothing runs this
        # row's waiting jobs either.
        await _fail_open_jobs(db, agent_id, pending_too=True)
        await AgentCRUD.save_agent(db, agent)
        logger.info(
            "Revoked API key and recovery secret for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent)

    # ====================================================================
    # State transition methods
    # ====================================================================

    @staticmethod
    async def approve_agent(
        db: AsyncSession, agent_id: UUID, *, actor_is_admin: bool
    ) -> tuple[AgentOption, str]:
        """
        Approve a pending agent and generate its API key.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Tuple of (agent, plaintext_api_key)

        Raises:
            AgentNotFoundException: If agent not found
            ValidationException: If the agent is already active, or in a
                status it cannot be approved from
            CheckBusyException: A non-admin's wait for the placement lock or
                the agent's row ran out
        """

        # A non-admin's approval is judged under the placement lock, taken
        # before the agent's row: a write placing a synthetic check by a
        # selector the agent matches is waited for and seen. The row is then
        # held within the request wait, so the placement lock is never held
        # past it.
        if not actor_is_admin:
            if not await CheckCRUD.hold_placement(db):
                raise CheckBusyException()
            if not await CheckCRUD.hold_agent_for_placement(
                db, agent_id, for_update=True
            ):
                raise CheckBusyException()
        # Locked against a heartbeat that would change the tags judged below.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        if agent.approval_status == "active":
            raise ValidationException("Agent is already approved")
        _require_status(agent, _APPROVABLE, "approved")
        # Approval starts every synthetic check the agent's name or tags already
        # match: putting that code on a new host is an admin's.
        if await AgentAssignmentCoreService.synthetic_checks_reaching(db, agent):
            require_admin_actor(actor_is_admin=actor_is_admin)

        # Generate agent-specific API key
        api_key = new_agent_key()
        key_hash = await bcrypt_hash_threaded(api_key)

        agent.approval_status = AgentApprovalStatus.ACTIVE
        agent.api_key_hash = key_hash
        agent.api_key_created_at = utc_now()
        agent.approved_at = utc_now()
        agent.status_changed_at = utc_now()

        await AgentCRUD.save_agent(db, agent)
        logger.info("Approved agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent), api_key

    @staticmethod
    async def reject_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None = None
    ) -> AgentOption:
        """
        Reject a pending agent.

        Args:
            db: Database session
            agent_id: Agent UUID
            reason: Optional rejection reason

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, (AgentApprovalStatus.PENDING,), "rejected")

        agent.approval_status = AgentApprovalStatus.REJECTED
        agent.status_reason = reason
        agent.status_changed_at = utc_now()

        await _fail_open_jobs(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info("Rejected agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def pause_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None = None
    ) -> AgentOption:
        """
        Pause an active agent.

        Args:
            db: Database session
            agent_id: Agent UUID
            reason: Optional pause reason

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        # Locked, as each move out of active is: an agent request in flight
        # holds the row (`require_still_admitted`) and finishes first.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, (AgentApprovalStatus.ACTIVE,), "paused")

        agent.approval_status = AgentApprovalStatus.PAUSED
        agent.status_reason = reason
        agent.status_changed_at = utc_now()

        await _fail_open_jobs(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info("Paused agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def resume_agent(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Resume a paused agent.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, (AgentApprovalStatus.PAUSED,), "resumed")

        agent.approval_status = AgentApprovalStatus.ACTIVE
        agent.status_reason = None
        agent.status_changed_at = utc_now()

        await AgentCRUD.save_agent(db, agent)
        logger.info("Resumed agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def disable_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None = None
    ) -> AgentOption:
        """
        Disable an agent.

        Args:
            db: Database session
            agent_id: Agent UUID
            reason: Optional disable reason

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        # Locked: see pause_agent.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, _DISABLEABLE, "disabled")

        agent.approval_status = AgentApprovalStatus.DISABLED
        agent.status_reason = reason
        agent.status_changed_at = utc_now()

        await _fail_open_jobs(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info("Disabled agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def enable_agent(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Re-enable a disabled agent.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, (AgentApprovalStatus.DISABLED,), "enabled")

        agent.approval_status = AgentApprovalStatus.ACTIVE
        agent.status_reason = None
        agent.status_changed_at = utc_now()

        await AgentCRUD.save_agent(db, agent)
        logger.info("Enabled agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def archive_agent(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Archive an admitted agent: it gets no checks and is hidden from lists,
        while the agent, its checks and their history are kept.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
            ValidationException: If the agent is pending, rejected or archived
        """
        # Locked: see pause_agent.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, _ARCHIVABLE, "archived")

        agent.approval_status = AgentApprovalStatus.ARCHIVED
        agent.status_reason = None
        agent.status_changed_at = utc_now()

        await _fail_open_jobs(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info("Archived agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def restore_agent(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Restore an archived agent as disabled, so it runs nothing until enabled.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
            ValidationException: If the agent is not archived
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_status(agent, (AgentApprovalStatus.ARCHIVED,), "restored")

        agent.approval_status = AgentApprovalStatus.DISABLED
        agent.status_reason = None
        agent.status_changed_at = utc_now()

        await AgentCRUD.save_agent(db, agent)
        logger.info("Restored agent", extra={"agent_id": str(agent_id)})

        return AgentOption.model_validate(agent)

    @staticmethod
    async def force_reload(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Force agent config reload by updating checks_updated_at.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        agent.checks_updated_at = utc_now()

        await AgentCRUD.save_agent(db, agent)
        logger.info(
            "Forced config reload for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent)

    @staticmethod
    async def get_pending_agents(db: AsyncSession) -> list[PendingAgent]:
        """
        Get all agents with pending approval status.

        Args:
            db: Database session

        Returns:
            List of pending agents
        """
        return [
            PendingAgent.model_validate(row) for row in await AgentCRUD.list_pending(db)
        ]

    @staticmethod
    async def get_all_tags(db: AsyncSession) -> list[str]:
        """
        Get all unique tags from all agents.

        Flattens the per-agent tag arrays, trims whitespace, and returns a
        sorted unique list.

        Args:
            db: Database session

        Returns:
            Sorted list of unique tag strings
        """
        agents, _ = await AgentCoreService.list_agents(
            db, limit=10000, exclude_pending=True
        )

        tags_set = set()
        for agent in agents:
            for tag in agent.tags or []:
                tag = tag.strip()
                if tag:
                    tags_set.add(tag)

        return sorted(tags_set)

    @staticmethod
    async def get_admitted_agents(db: AsyncSession) -> list[AgentOption]:
        """
        Get all admitted agents (active, paused, or disabled).

        Excludes pending, rejected and archived. See AgentCRUD.get_admitted_agents for
        why "admitted" rather than "approved".

        Args:
            db: Database session

        Returns:
            List of admitted Agent objects ordered by name
        """
        return [
            AgentOption.model_validate(row)
            for row in await AgentCRUD.get_admitted_agents(db)
        ]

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
        return await AgentCRUD.get_active_agent_count(db, minutes)

    @staticmethod
    async def get_agent_metrics(
        db: AsyncSession, agent_ids: Sequence[UUID], cutoff_time: datetime
    ) -> dict[UUID, list[AgentMetricSample]]:
        """Each listed agent's metrics since cutoff, oldest first; one query."""
        by_agent: dict[UUID, list[AgentMetricSample]] = {
            agent_id: [] for agent_id in agent_ids
        }
        for row in await AgentCRUD.get_agent_metrics(db, agent_ids, cutoff_time):
            by_agent[row.agent_id].append(AgentMetricSample.model_validate(row))
        return by_agent
