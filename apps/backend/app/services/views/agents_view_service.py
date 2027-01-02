"""
Agents service - provides agent list data for web UI.

This web service acts as an aggregation layer, delegating to core services
while providing web-specific functionality and data aggregation.
"""

import re
from datetime import timedelta
from typing import Any
from uuid import UUID

from fastapi import Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    DuplicateResourceException,
    ValidationException,
)
from app.core.liveness import seen_live
from app.core.telemetry import record_exception_in_span, spanned
from app.models.enum_model import AgentApprovalStatus, MaintenanceJobKind, UserRole
from app.schemas.agent_schema import (
    AgentOption,
    AgentResponse,
    AgentUpdate,
    AgentUrls,
    PendingAgentRow,
)
from app.schemas.auth_schema import AuthedUser
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.schemas.pagination_schema import build_pagination
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger
from app.web.hx_responses import hx_empty_with_toast
from app.web.templates import templates

logger = get_logger("luxswirl.web.services.agents")

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# Statuses that keep an agent out while its row stays: deleting the row lets a
# still-running agent register again as pending.
_HELD_STATUSES = frozenset(
    {
        AgentApprovalStatus.PAUSED,
        AgentApprovalStatus.DISABLED,
        AgentApprovalStatus.REJECTED,
        AgentApprovalStatus.ARCHIVED,
    }
)


def _confirm_key(text: str) -> str:
    """`text` as a browser's text field can send it back: control characters
    gone (an input drops CR and LF from its value), whitespace runs as one
    space, the ends trimmed. An agent reports its own name and hostname, so
    either may carry characters no one can type."""
    return " ".join(_CONTROL_CHARS.sub("", text).split())


def build_agent_urls(request: Request, agent_id: UUID) -> AgentUrls:
    """Resolve every per-agent action URL by ROUTE NAME."""

    def u(name: str) -> str:
        # .path, not str(): url_for returns an ABSOLUTE url built from the scheme/host
        # this request arrived with. Behind TLS-terminating nginx that risks emitting
        # http:// links into an https:// page. Resolving by ROUTE NAME is the point;
        # the rendered href stays root-relative, exactly as it was hand-written.
        return request.url_for(name, agent_id=agent_id).path

    return AgentUrls(
        force_reload=u("agents.force_reload"),
        edit_form=u("agents.edit"),
        runs=u("agents.runs"),
        import_export_form=u("agent_checks.transfer_form"),
        view_checks=f"{request.url_for('dashboard.index').path}?agent_id={agent_id}",
        key_management_panel=u("agent_keys.show"),
        generate_key=u("agent_keys.create"),
        approve=u("agents.approve"),
        reject=u("agents.reject"),
        pause=u("agents.pause"),
        resume=u("agents.resume"),
        disable=u("agents.disable"),
        enable=u("agents.enable"),
        archive=u("agents.archive"),
        restore=u("agents.restore"),
        delete=u("agents.delete"),
        delete_impact=u("agents.delete_impact"),
        update=u("agents.update"),
        regenerate_key=u("agent_keys.regenerate"),
        revoke_key=u("agent_keys.delete"),
    )


def checks_run_between(totals: list[int | None]) -> list[int | None]:
    """How many checks ran between each heartbeat and the one before, from the
    running totals the heartbeats carry. A total lower than the last is a restarted
    agent's: what it has run since. None where there is nothing to count from: the
    first heartbeat, and one with no total."""
    runs: list[int | None] = []
    last: int | None = None
    for total in totals:
        if total is None or last is None:
            runs.append(None)
        else:
            runs.append(total - last if total >= last else total)
        last = last if total is None else total
    return runs


class AgentData:
    """Data structure for agent list display."""

    def __init__(
        self,
        agent: AgentResponse,
        total_checks: int,
        enabled_checks: int,
        cpu_sparkline: list[float | None],
        memory_sparkline: list[float | None],
        queue_sparkline: list[int | None],
        checks_executed_sparkline: list[int | None],
        fd_sparkline: list[int | None],
        subprocess_sparkline: list[int | None],
        default_heartbeat: int,
        default_check_sync: int,
        urls: AgentUrls,
    ):
        self.agent = agent
        self.urls = urls
        self.total_checks = total_checks
        self.enabled_checks = enabled_checks
        self.cpu_sparkline = cpu_sparkline
        self.memory_sparkline = memory_sparkline
        self.queue_sparkline = queue_sparkline
        self.checks_executed_sparkline = checks_executed_sparkline
        self.fd_sparkline = fd_sparkline
        self.subprocess_sparkline = subprocess_sparkline
        self.default_heartbeat = default_heartbeat
        self.default_check_sync = default_check_sync


class AgentsViewService:
    """Service for agents page data aggregation."""

    @staticmethod
    @spanned()
    async def get_agents_with_check_counts(
        db: AsyncSession,
        request: Request,
        active_only: bool = False,
        search: str | None = None,
        hours: int = 4,
        limit: int = 20,
        offset: int = 0,
        exclude_pending: bool = False,
        archived: bool = False,
        rejected: bool = False,
    ) -> tuple[list[AgentData], int]:
        """
        Get agents with their check counts.

        Args:
            db: Database session
            active_only: Only show active agents
            search: Search in agent_name, hostname, or ip_address
            hours: Hours of metrics history to include
            limit: Max results per page
            offset: Pagination offset
            exclude_pending: Exclude agents with pending/rejected approval status
            archived: List archived agents alone (otherwise they are left out)
            rejected: List rejected agents alone; with `archived`, both

        Returns:
            Tuple of (agent data list, total count)
        """
        # Get agents
        agents, total = await AgentCoreService.list_agent_responses(
            db,
            active_only=active_only,
            search=search,
            limit=limit,
            offset=offset,
            exclude_pending=exclude_pending,
            archived=archived,
            rejected=rejected,
        )

        # One query each for the whole page's check counts and metrics.
        agent_ids = [agent.id for agent in agents]
        check_counts = await CheckCoreService.check_counts_by_agent(db, agent_ids)
        metrics_by_agent = await AgentCoreService.get_agent_metrics(
            db, agent_ids, utc_now() - timedelta(hours=hours)
        )

        def get_agent_data(agent: AgentResponse) -> AgentData:
            counts = check_counts[agent.id]
            # Sparklines with smart bucketing (max 200 samples for performance)
            all_metrics = metrics_by_agent[agent.id]

            checks_run = checks_run_between([m.checks_executed for m in all_metrics])
            checks_executed_sparkline: list[int | None] = []

            # Smart bucketing: ~200 samples max, but use appropriate aggregation per metric
            max_samples = 200
            # post-db-filter: every sample in the window is drawn or bucketed into the sparkline
            if len(all_metrics) <= max_samples:
                # Few enough points - use all data
                cpu_sparkline = [
                    float(m.cpu_percent) if m.cpu_percent is not None else None
                    for m in all_metrics
                ]
                memory_sparkline = [
                    float(m.memory_mb) if m.memory_mb is not None else None
                    for m in all_metrics
                ]
                queue_sparkline: list[int | None] = [
                    m.queue_depth if m.queue_depth is not None else 0
                    for m in all_metrics
                ]
                checks_executed_sparkline = checks_run
                fd_sparkline = [
                    m.open_file_descriptors
                    if m.open_file_descriptors is not None
                    else None
                    for m in all_metrics
                ]
                subprocess_sparkline = [
                    m.subprocess_count if m.subprocess_count is not None else None
                    for m in all_metrics
                ]
            else:
                # Too many points - bucket with appropriate aggregation
                # Rounded up, so the buckets fit max_samples and the newest is kept.
                # post-db-filter: every sample in the window is drawn or bucketed into the sparkline
                bucket_size = -(-len(all_metrics) // max_samples)
                cpu_sparkline = []
                memory_sparkline = []
                queue_sparkline = []
                fd_sparkline = []
                subprocess_sparkline = []

                # post-db-filter: every sample in the window is drawn or bucketed into the sparkline
                for i in range(0, len(all_metrics), bucket_size):
                    bucket = all_metrics[i : i + bucket_size]

                    # CPU: Average (typical usage)
                    cpu_vals = [
                        m.cpu_percent for m in bucket if m.cpu_percent is not None
                    ]
                    cpu_sparkline.append(
                        float(sum(cpu_vals) / len(cpu_vals)) if cpu_vals else None
                    )

                    # Memory: Average (typical usage)
                    mem_vals = [m.memory_mb for m in bucket if m.memory_mb is not None]
                    memory_sparkline.append(
                        float(sum(mem_vals) / len(mem_vals)) if mem_vals else None
                    )

                    # Queue Depth: MAX (catch spikes - critical for monitoring!)
                    queue_vals = [
                        m.queue_depth for m in bucket if m.queue_depth is not None
                    ]
                    queue_sparkline.append(max(queue_vals) if queue_vals else 0)

                    # Checks Executed: SUM (total in bucket)
                    ran = [n for n in checks_run[i : i + bucket_size] if n is not None]
                    checks_executed_sparkline.append(sum(ran) if ran else None)

                    # File Descriptors: MAX (catch leaks - critical!)
                    fd_vals = [
                        m.open_file_descriptors
                        for m in bucket
                        if m.open_file_descriptors is not None
                    ]
                    fd_sparkline.append(max(fd_vals) if fd_vals else None)

                    # Subprocesses: MAX (catch leaks - critical!)
                    sub_vals = [
                        m.subprocess_count
                        for m in bucket
                        if m.subprocess_count is not None
                    ]
                    subprocess_sparkline.append(max(sub_vals) if sub_vals else None)

            return AgentData(
                agent=agent,
                total_checks=counts.total,
                enabled_checks=counts.enabled,
                cpu_sparkline=cpu_sparkline,
                memory_sparkline=memory_sparkline,
                queue_sparkline=queue_sparkline,
                checks_executed_sparkline=checks_executed_sparkline,
                fd_sparkline=fd_sparkline,
                subprocess_sparkline=subprocess_sparkline,
                default_heartbeat=settings.server.default_heartbeat_interval,
                default_check_sync=settings.server.default_check_sync_interval,
                urls=build_agent_urls(request, agent.id),
            )

        agent_data = [get_agent_data(agent) for agent in agents]

        return agent_data, total

    # ====================================================================
    # Web-specific operations. Each owns the core call AND the response/context —
    # a view that only relays to core is a hollow seam (fw.no_passthrough_view_service).
    # ====================================================================

    @staticmethod
    @spanned(ids=("agent_id",))
    async def build_delete_impact_context(
        db: AsyncSession, request: Request, agent_id: UUID, current_user: AuthedUser
    ) -> dict[str, Any]:
        """What deleting the agent removes, for its delete confirmation, and how
        many of its checks other agents run now, which stop there too.

        An agent still running (last seen within its silence threshold,
        `seen_live`) registers again as pending once deleted, so its
        confirmation says so and offers what keeps it out instead, where that
        action applies (Reject for a pending agent, Disable for an active one:
        a disabled agent is refused, so it never registers again and runs
        nothing), beside "Delete anyway". A paused, disabled, rejected or archived agent
        (`held`) always warns, whatever `last_seen` says, and keeps the usual
        button.
        """
        agent = await AgentCoreService.get_agent(db, agent_id)
        # A paused, disabled, rejected or archived agent: its heartbeats are refused (or,
        # rejected, answered with its status), so `last_seen` says nothing
        # about whether it still runs. Its confirmation always warns.
        held = agent.approval_status in _HELD_STATUSES
        # One that said it was stopping does not run, however lately it was seen.
        live = (
            not held
            and agent.stopped_at is None
            and seen_live(agent.last_seen, agent.heartbeat_interval, utc_now())
        )
        urls = build_agent_urls(request, agent_id)
        return {
            "request": request,
            "current_user": current_user,
            "agent_id": agent_id,
            "check_count": agent.check_count,
            "shared_check_count": (
                await AgentAssignmentCoreService.count_owned_run_elsewhere(db, agent_id)
            ),
            "result_count": await CheckResultCoreService.count_deleted_with_agent(
                db, agent_id
            ),
            "on_delete": await CheckDependencyCoreService.told_delete(
                db,
                agent_id=agent_id,
                actor_is_admin=current_user.role == UserRole.ADMIN,
            ),
            "live": live,
            "held": held,
            "last_seen": agent.last_seen,
            # What keeps it out without deleting it, where that action
            # applies: Reject for a pending agent, Disable for an active one.
            "reject_url": urls.reject
            if live and agent.approval_status == AgentApprovalStatus.PENDING
            else None,
            "disable_url": urls.disable
            if live and agent.approval_status == AgentApprovalStatus.ACTIVE
            else None,
        }

    @staticmethod
    @spanned(ids=("agent_id",))
    async def enqueue_delete(
        db: AsyncSession,
        agent_id: UUID,
        confirm_name: str,
        current_user: AuthedUser,
    ) -> MaintenanceJobResponse:
        """Enqueue an agent_delete maintenance job; returns the job row.

        Raises:
            AgentNotFoundException: no such agent, so no job is queued.
            ValidationException: `confirm_name` is not the agent's name as the
                confirmation shows it.
            DuplicateResourceException: a delete of this agent is still in
                flight, queued by another user (`MaintenanceJobQueuedException`)
                or by this one with other rights.
        """
        agent = await AgentCoreService.get_agent(db, agent_id)
        expected = AgentsViewService._delete_confirm_name(
            agent.agent_name, agent.hostname, agent_id
        )
        if _confirm_key(confirm_name) != expected:
            raise ValidationException(f"Type {expected} exactly to delete this agent.")
        # Refused now, as well as when the job runs, so the form says so.
        actor_is_admin = current_user.role == UserRole.ADMIN
        await AgentCoreService.require_may_delete(
            db, agent_id, actor_is_admin=actor_is_admin
        )
        return await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.AGENT_DELETE,
            target_id=agent_id,
            owner_id=current_user.id,
            actor_is_admin=actor_is_admin,
        )

    # Agent lifecycle actions. Each of these owns BOTH the core call and the HTMX
    # response: the view is the web seam, so the display name, the toast text and the
    # follow-up events are its job, not the router's. Returning the response here also
    # keeps these routes on ONE surface (HTML) — they used to hand back JSON that the
    # UI never read (fw.web_routers_single_surface).

    @staticmethod
    def _delete_confirm_name(
        agent_name: str | None, hostname: str | None, agent_id: UUID
    ) -> str:
        """The name a delete is confirmed with: the display name as a text
        field can carry it (see `_confirm_key`), or the id when nothing of the
        name survives that."""
        key = _confirm_key(
            AgentsViewService._display_name(agent_name, hostname, agent_id)
        )
        return key or str(agent_id)

    @staticmethod
    def _display_name(
        agent_name: str | None, hostname: str | None, agent_id: UUID
    ) -> str:
        """How a toast names an agent: its name, else its hostname, else its id."""
        return agent_name or hostname or str(agent_id)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def approve_agent(
        db: AsyncSession,
        agent_id: UUID,
        current_user: AuthedUser,
        tags_shown: str | None,
    ) -> HTMLResponse:
        """Approve an agent (auto-generating its API key) and report it."""
        agent, _api_key = await AgentCoreService.approve_agent(
            db,
            agent_id,
            actor_is_admin=current_user.role == UserRole.ADMIN,
            tags_shown=tags_shown,
        )
        logger.info("Agent approved via web", extra={"agent_id": str(agent_id)})
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' approved successfully",
            extra_events={"refreshPage": {}},
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def reject_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None
    ) -> HTMLResponse:
        """Reject an agent and refresh the pending-count badge."""
        agent = await AgentCoreService.reject_agent(db, agent_id, reason)
        logger.info("Agent rejected via web", extra={"agent_id": str(agent_id)})
        pending_count = await AgentCoreService.get_pending_count(db)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' rejected",
            extra_events={"updatePendingCount": {"count": pending_count}},
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def pause_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None
    ) -> HTMLResponse:
        agent = await AgentCoreService.pause_agent(db, agent_id, reason)
        logger.info("Agent paused successfully", extra={"agent_id": str(agent_id)})
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' paused"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def resume_agent(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        agent = await AgentCoreService.resume_agent(db, agent_id)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' resumed"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def disable_agent(
        db: AsyncSession, agent_id: UUID, reason: str | None
    ) -> HTMLResponse:
        agent = await AgentCoreService.disable_agent(db, agent_id, reason)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' disabled"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def enable_agent(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        agent = await AgentCoreService.enable_agent(db, agent_id)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' enabled"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def archive_agent(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        agent = await AgentCoreService.archive_agent(db, agent_id)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' archived"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def restore_agent(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        agent = await AgentCoreService.restore_agent(db, agent_id)
        return hx_empty_with_toast(
            f"Agent '{AgentsViewService._display_name(agent.agent_name, agent.hostname, agent.id)}' restored as disabled"
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def force_reload(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        await AgentCoreService.force_reload(db, agent_id)
        logger.info("Forced config reload for agent", extra={"agent_id": str(agent_id)})
        return hx_empty_with_toast("Config reload triggered")

    @staticmethod
    @spanned(ids=("agent_id",))
    async def generate_agent_key(
        db: AsyncSession, request: Request, current_user: AuthedUser, agent_id: UUID
    ) -> Response:
        """Generate the initial API key and render the show-it-once panel.

        Raises ValueError if the agent already has a key.
        """
        agent, plaintext_key = await AgentKeyCoreService.generate_agent_key(
            db, agent_id
        )
        return AgentsViewService._render_key_panel(
            request,
            current_user,
            agent,
            plaintext_key,
            recoverable=await AgentKeyCoreService.can_recover_key(db, agent_id),
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def regenerate_agent_key(
        db: AsyncSession, request: Request, current_user: AuthedUser, agent_id: UUID
    ) -> Response:
        """Regenerate the API key (revoking the old one) and render the panel."""
        agent, plaintext_key = await AgentKeyCoreService.regenerate_agent_key(
            db, agent_id
        )
        return AgentsViewService._render_key_panel(
            request,
            current_user,
            agent,
            plaintext_key,
            recoverable=await AgentKeyCoreService.can_recover_key(db, agent_id),
        )

    @staticmethod
    def _render_key_panel(
        request: Request,
        current_user: AuthedUser,
        agent: AgentOption,
        plaintext_key: str,
        *,
        recoverable: bool,
    ) -> Response:
        """Render the 'key generated — copy it once' panel."""
        return templates.TemplateResponse(
            request,
            "partials/panels/registration_keys/agent_key_generated_panel.html",
            AgentsViewService.build_key_generated_panel_context(
                request, current_user, agent, plaintext_key, recoverable=recoverable
            ),
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def revoke_agent_key(db: AsyncSession, agent_id: UUID) -> HTMLResponse:
        await AgentKeyCoreService.revoke_agent_key(db, agent_id)
        return hx_empty_with_toast("API key revoked successfully")

    # ------------------------------------------------------------------
    # Page / partial / form context builders.
    # ------------------------------------------------------------------

    @staticmethod
    @spanned()
    async def build_agents_list_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        active_only: bool,
        search: str | None,
        hours: int,
        page: int,
        per_page: int | None,
        *,
        archived: bool = False,
        rejected: bool = False,
    ) -> dict[str, Any]:
        """Full /agents page context; the archived agents only, when `archived`,
        and the rejected ones only, when `rejected` (both when both)."""
        if per_page is None:
            per_page = await SettingsCoreService.get_setting(
                db, "general.default_page_size", 50
            )
        offset = (page - 1) * per_page

        pending_agents = await AgentCoreService.get_pending_agents(db)
        agent_data, total = await AgentsViewService.get_agents_with_check_counts(
            db=db,
            request=request,
            active_only=active_only,
            search=search if search else None,
            hours=hours,
            limit=per_page,
            offset=offset,
            exclude_pending=True,
            archived=archived,
            rejected=rejected,
        )
        pagination = build_pagination(
            page=page,
            per_page=per_page,
            total=total,
            filters={
                "active_only": active_only,
                "archived": archived,
                "rejected": rejected,
                "search": search,
                "hours": hours,
            },
        )
        return {
            "request": request,
            "current_user": current_user,
            "total": total,
            "agent_data": agent_data,
            "pending_agents": [
                PendingAgentRow(**dict(a), urls=build_agent_urls(request, a.id))
                for a in pending_agents
            ],
            "active_only": active_only,
            "archived": archived,
            "rejected": rejected,
            "search": search,
            "hours": hours,
            "pagination": pagination,
            # The page's own path: filters and pagination re-request it.
            "list_url": str(request.app.url_path_for("agents.index")),
            "page_title": "Agents",
            "default_heartbeat": settings.server.default_heartbeat_interval,
            "default_check_sync": settings.server.default_check_sync_interval,
            "now_timestamp": utc_now().timestamp(),
        }

    @staticmethod
    @spanned(ids=("agent_id",))
    async def build_edit_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, agent_id: UUID
    ) -> dict[str, Any] | None:
        """Edit-form panel context. Returns None if agent not found."""
        agent = await AgentCoreService.get_agent(db, agent_id)
        if not agent:
            return None
        available_agent_tags = await AgentCoreService.get_all_tags(db)
        check_count = agent.check_count
        return {
            "request": request,
            "current_user": current_user,
            "agent": agent,
            "check_count": check_count,
            "delete_confirm_name": AgentsViewService._delete_confirm_name(
                agent.agent_name, agent.hostname, agent_id
            ),
            "default_heartbeat": settings.server.default_heartbeat_interval,
            "default_check_sync": settings.server.default_check_sync_interval,
            "available_agent_tags": available_agent_tags,
            "eligible_parent_checks": await CheckDependencyCoreService.list_agent_parent_rows(
                db, agent_id, agent.depends_on_check_id
            ),
            "agent_urls": build_agent_urls(request, agent_id),
        }

    @staticmethod
    @spanned(ids=("agent_id",))
    async def build_key_management_panel_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, agent_id: UUID
    ) -> dict[str, Any] | None:
        """Key-management-panel context. Returns None if agent not found."""
        agent = await AgentCoreService.get_agent(db, agent_id)
        if not agent:
            return None
        return {
            "request": request,
            "current_user": current_user,
            "agent": agent,
            "agent_urls": build_agent_urls(request, agent_id),
        }

    @staticmethod
    def build_key_generated_panel_context(
        request: Request,
        current_user: AuthedUser,
        agent: AgentOption,
        plaintext_key: str,
        *,
        recoverable: bool,
    ) -> dict[str, Any]:
        """'Key generated — copy this once' panel context. `recoverable`:
        whether the agent can fetch the key (it holds a recovery secret the
        server still has); after a revoke it cannot, and registers again."""
        return {
            "request": request,
            "current_user": current_user,
            "agent": agent,
            "plaintext_key": plaintext_key,
            "recoverable": recoverable,
        }

    # ------------------------------------------------------------------
    # Mutation orchestrators.
    # ------------------------------------------------------------------

    @staticmethod
    @spanned(ids=("agent_id",))
    async def handle_update_agent_form(
        db: AsyncSession,
        agent_id: UUID,
        form_kwargs: dict[str, str],
        current_user: AuthedUser,
    ) -> tuple[str, str, int]:
        """
        Apply an agent-update form. Returns (kind, message, status):
          kind ∈ {"success", "error"}
        `form_kwargs` holds the fields the form posted, as text: one posted
        blank is cleared (a number then runs at its default), and one not
        posted is left as it is. The name cannot be cleared once an agent has
        one. Trims & coerces form fields, then triggers force_reload so the
        agent picks up the new config on the next heartbeat.
        """
        try:
            update_dict: dict[str, Any] = {}
            agent = await AgentCoreService.get_agent(db, agent_id)

            agent_name = form_kwargs.get("agent_name")
            if agent_name is not None:
                if agent_name.strip():
                    update_dict["agent_name"] = agent_name.strip()
                elif agent.agent_name:
                    raise ValueError("Agent name is required")

            hostname = form_kwargs.get("hostname")
            if hostname is not None:
                update_dict["hostname"] = hostname.strip() or None

            tags = form_kwargs.get("tags")
            if tags is not None:
                parsed_tags = [t.strip() for t in tags.split(",") if t.strip()]
                # None posted for an agent that has none changes nothing, so it
                # is left out: a tag change waits for the placement lock.
                if parsed_tags or agent.tags:
                    update_dict["tags"] = parsed_tags or None

            parent = form_kwargs.get("depends_on_check_id")
            if parent is not None:
                update_dict["depends_on_check_id"] = parent.strip() or None

            # Blank or 0 clears the setting (stored as unset); any
            # other value goes to AgentUpdate, whose bounds refuse it if out of
            # range. A value that is not a number is refused here.
            def _parse_int(v: str | None, name: str) -> None:
                if v is None:
                    return
                try:
                    update_dict[name] = int(v.strip() or 0) or None
                except ValueError as exc:
                    record_exception_in_span(exc)
                    raise ValueError(f"{name} must be a whole number") from None

            def _parse_float(v: str | None, name: str) -> None:
                if v is None:
                    return
                try:
                    update_dict[name] = float(v.strip() or 0) or None
                except ValueError as exc:
                    record_exception_in_span(exc)
                    raise ValueError(f"{name} must be a number") from None

            _parse_int(form_kwargs.get("heartbeat_interval"), "heartbeat_interval")
            _parse_int(form_kwargs.get("check_sync_interval"), "check_sync_interval")
            _parse_int(form_kwargs.get("report_interval"), "report_interval")
            _parse_int(form_kwargs.get("report_batch_size"), "report_batch_size")
            _parse_int(
                form_kwargs.get("report_max_files_per_batch"),
                "report_max_files_per_batch",
            )
            _parse_int(
                form_kwargs.get("report_process_interval"), "report_process_interval"
            )
            _parse_int(
                form_kwargs.get("report_max_queue_size"), "report_max_queue_size"
            )
            _parse_float(
                form_kwargs.get("report_backpressure_threshold"),
                "report_backpressure_threshold",
            )
            _parse_int(
                form_kwargs.get("max_concurrent_checks"), "max_concurrent_checks"
            )
            _parse_int(form_kwargs.get("watchdog_interval"), "watchdog_interval")
            _parse_int(
                form_kwargs.get("watchdog_stall_threshold"), "watchdog_stall_threshold"
            )

            log_level = form_kwargs.get("log_level")
            if log_level is not None:
                ll = str(log_level).strip()
                update_dict["log_level"] = ll if ll else None

            update_data = AgentUpdate(**update_dict)
            await AgentCoreService.update_agent_response(
                db,
                agent_id,
                update_data,
                actor_is_admin=current_user.role == UserRole.ADMIN,
            )
            await AgentsViewService.force_reload(db, agent_id)
            logger.info(
                "Updated agent via web UI",
                extra={"agent_id": str(agent_id)},
            )
            return "success", "Agent updated successfully!", 200
        except AgentNotFoundException as exc:
            record_exception_in_span(exc)
            return "error", f"Agent not found: {agent_id}", 404
        except DuplicateResourceException as e:
            record_exception_in_span(e)
            return "error", e.message, 409
