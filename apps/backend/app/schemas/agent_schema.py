"""
Pydantic schemas for Agent domain.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, Field

from app.models.enum_model import AgentApprovalStatus, AgentStatus
from app.schemas.base_schema import (
    AgentTagList,
    BaseSchema,
    IpAddressText,
    PlainText,
    ReportedCount,
    ReportedFigure,
    StorableText,
    TimestampSchema,
    fits_count_column,
)
from app.schemas.server_watch_schema import AgentServerWatch, ReportedServerWatch


class AgentRegisterRequest(BaseSchema):
    """Schema for agent registration (before approval)."""

    hostname: PlainText | None = Field(
        None, max_length=255, description="Agent hostname"
    )
    ip_address: IpAddressText = Field(
        None, max_length=45, description="Agent IP address"
    )
    version: PlainText | None = Field(None, max_length=50, description="Agent version")
    tags: AgentTagList | None = Field(None, description="Agent tags")

    model_config = {
        "json_schema_extra": {
            "example": {
                "hostname": "web01.example.com",
                "ip_address": "10.0.1.100",
                "version": "1.0.0",
                "tags": ["production", "web"],
            }
        }
    }


class AgentRegisterResponse(BaseSchema):
    """Schema for agent registration response."""

    agent_id: UUID = Field(..., description="Assigned agent UUID")
    status: AgentApprovalStatus = Field(
        ..., description="Registration status (always pending: an operator approves)"
    )
    message: str = Field(..., description="Human-readable message")
    recovery_secret: str = Field(
        ...,
        description=(
            "This agent's recovery secret, returned once and never again. "
            "recover-key needs it (header X-Agent-Recovery-Secret) together with "
            "the registration key; store it with the agent id."
        ),
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "agent_id": "550e8400-e29b-41d4-a716-446655440000",
                "status": "pending",
                "message": "Agent registered. Awaiting approval.",
                "recovery_secret": "luxswirl_rs_<64 hex characters>",
            }
        }
    }


class AgentBase(BaseSchema):
    """Base schema for Agent with common fields."""

    agent_name: str | None = Field(
        None, max_length=255, description="Agent name (None until approved)"
    )
    hostname: str | None = Field(None, max_length=255, description="Agent hostname")
    ip_address: str | None = Field(None, max_length=45, description="Agent IP address")
    version: str | None = Field(None, max_length=50, description="Agent version")
    tags: list[str] | None = Field(None, description="Tags for grouping/filtering")


class AgentCreate(AgentBase):
    """Schema for creating a new agent.

    The fields are validated here, not on AgentBase, which also reads stored rows.
    """

    agent_name: PlainText | None = Field(
        None, max_length=255, description="Agent name (None until approved)"
    )
    hostname: PlainText | None = Field(
        None, max_length=255, description="Agent hostname"
    )
    ip_address: IpAddressText = Field(
        None, max_length=45, description="Agent IP address"
    )
    version: PlainText | None = Field(None, max_length=50, description="Agent version")
    tags: AgentTagList | None = Field(None, description="Tags for grouping/filtering")
    agent_run_id: StorableText | None = Field(
        None, max_length=255, description="Current run ID (UUID)"
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "agent_name": "prod-web-01",
                "hostname": "web01.example.com",
                "ip_address": "10.0.1.100",
                "version": "1.0.0",
                "tags": ["production", "web", "us-east-1"],
            }
        }
    }


class AgentUpdate(BaseSchema):
    """Schema for updating an agent."""

    agent_name: PlainText | None = Field(None, min_length=1, max_length=255)
    agent_run_id: StorableText | None = None
    hostname: PlainText | None = Field(None, max_length=255)
    ip_address: IpAddressText = Field(None, max_length=45)
    version: PlainText | None = Field(None, max_length=50)
    tags: AgentTagList | None = None
    heartbeat_interval: int | None = Field(
        None, ge=1, le=600, description="Heartbeat interval in seconds"
    )
    check_sync_interval: int | None = Field(
        None, ge=1, le=600, description="Check sync interval in seconds"
    )

    depends_on_check_id: UUID | None = Field(
        None,
        description="The check the agent's connection depends on, run by another "
        "agent: while it, or a check above it, is down, the agent's silence is not "
        "told. Null clears it",
    )

    # Reporter configuration
    report_interval: int | None = Field(
        None, ge=1, le=300, description="Reporter batch send interval in seconds"
    )
    report_batch_size: int | None = Field(
        None, ge=10, le=5000, description="Reporter batch size in results"
    )
    report_max_files_per_batch: int | None = Field(
        None, ge=1, le=100, description="Max stored reports to process per batch"
    )
    report_process_interval: int | None = Field(
        None,
        ge=1,
        le=300,
        description="Interval for processing stored reports in seconds",
    )
    report_max_queue_size: int | None = Field(
        None, ge=100, le=50000, description="Maximum results queue size"
    )
    report_backpressure_threshold: float | None = Field(
        None, ge=0.1, le=1.0, description="Backpressure threshold 0.0-1.0"
    )

    # Performance tuning
    max_concurrent_checks: int | None = Field(
        None, ge=1, le=1000, description="Maximum concurrent checks"
    )
    watchdog_interval: int | None = Field(
        None, ge=5, le=300, description="Watchdog check interval in seconds"
    )
    watchdog_stall_threshold: int | None = Field(
        None, ge=1, le=10, description="Watchdog stall threshold count"
    )

    # Logging configuration
    log_level: StorableText | None = Field(
        None,
        pattern="^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$",
        description="Logging level",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "version": "1.0.1",
                "tags": ["production", "web", "us-east-1", "updated"],
                "heartbeat_interval": 60,
                "check_sync_interval": 60,
                "report_interval": 10,
                "report_batch_size": 500,
                "max_concurrent_checks": 200,
                "log_level": "INFO",
            }
        }
    }


class AgentInDB(AgentBase, TimestampSchema):
    """Schema for agent in database (includes all fields)."""

    id: UUID = Field(..., description="Agent UUID")
    agent_run_id: str | None = Field(None, description="Current run ID")
    first_seen: datetime = Field(..., description="When agent was first seen")
    last_seen: datetime = Field(..., description="When agent last reported")
    # The agent edit form and the key panel read these. They are plain columns;
    # the seam conversion simply did not carry them, so both panels raised
    # UndefinedError once the sweep actually reached them.
    approval_status: AgentApprovalStatus | None = Field(
        None, description="Registration triage state"
    )
    api_key_created_at: datetime | None = Field(
        None, description="When the agent's API key was issued"
    )
    # Agent-reported config and telemetry the panels render. Plain columns;
    # the view-seam conversion carried none of them, so each agent panel raised
    # UndefinedError the moment the route-smoke sweep actually reached it.
    heartbeat_interval: int | None = None
    check_sync_interval: int | None = None
    # The check whose outage holds back the alert of this agent's silence.
    depends_on_check_id: UUID | None = None
    max_concurrent_checks: int | None = None
    log_level: str | None = None
    report_batch_size: int | None = None
    report_interval: int | None = None
    report_process_interval: int | None = None
    report_max_queue_size: int | None = None
    report_max_files_per_batch: int | None = None
    report_backpressure_threshold: float | None = None
    watchdog_interval: int | None = None
    watchdog_stall_threshold: int | None = None
    queue_depth: int | None = None
    checks_executed_total: int | None = None
    stored_reports_count: int | None = None
    stored_reports_oldest_timestamp: ReportedFigure = None
    dead_letter_count: int | None = None
    # The processes it has started that are still there, dead ones included, as its
    # last heartbeat said; null while it is stopped.
    subprocess_count: int | None = None
    server_watch: AgentServerWatch | None = Field(
        None,
        description="How the agent watches this server and tells its owner itself when "
        "it cannot reach it, or when it cannot send alerts; null for one that does not",
    )
    # The agent's clock lead when its clock state (FAST or REFUSING,
    # app/core/clock_lead.py) last changed, and when; both null while OK.
    clock_ahead_seconds: int | None = None
    clock_ahead_at: datetime | None = None
    # Results refused as stamped more than 5 minutes ahead of the server, each
    # once, in the episode since `future_refused_since` (a refusal more than a
    # day after the last starts a new one), and when the last was.
    future_refused_count: int = 0
    future_refused_since: datetime | None = None
    last_future_refusal_at: datetime | None = None
    status_reason: str | None = None
    api_key_last_used: datetime | None = None

    # A BOOLEAN, deliberately not the hash. The template only ever asked
    # `{% if agent.api_key_hash %}` — "does this agent have a key" — and putting
    # a credential hash on a DTO that reaches a template would be a regression
    # dressed up as a port.
    has_api_key: bool = False

    # Computed on the ORM row; carried as a value so nothing lazy-loads.
    success_rate: float | None = None


class AgentResponse(AgentInDB):
    """Schema for agent API responses."""

    is_online: bool = Field(..., description="Whether agent is currently online")
    stopped_at: datetime | None = Field(
        None,
        description="When the agent said it was stopping cleanly, until it starts "
        "again; null while it runs and for one that went silent without a word",
    )
    uptime_seconds: float | None = Field(None, description="Agent uptime in seconds")
    check_count: int | None = Field(None, description="Number of checks configured")

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "550e8400-e29b-41d4-a716-446655440000",
                "agent_name": "prod-web-01",
                "agent_run_id": "550e8400-e29b-41d4-a716-446655440001",
                "hostname": "web01.example.com",
                "ip_address": "10.0.1.100",
                "version": "1.0.0",
                "tags": ["production", "web"],
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T12:00:00Z",
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-01T12:00:00Z",
                "is_online": True,
                "uptime_seconds": 43200.0,
                "check_count": 5,
            }
        }
    }


class AgentOption(BaseSchema):
    """One agent in a picker: what a form needs to list and choose it."""

    id: UUID
    agent_name: str | None = None
    hostname: str | None = None
    tags: list[str] | None = None
    approval_status: AgentApprovalStatus | None = None


# Names an agent sends of what it can do; one this server does not know is kept.
AgentFeatures = Annotated[
    list[Annotated[StorableText, Field(max_length=64)]], Field(max_length=50)
]


# An agent's last error as its column holds it: cut, never refused.
MAX_LAST_ERROR = 1000


def _cut_last_error(text: str) -> str:
    return text[:MAX_LAST_ERROR]


LastErrorText = Annotated[StorableText, AfterValidator(_cut_last_error)]


# A negative count is refused; the bound comes before the validator, or pydantic
# writes it into the API document as no JSON Schema keyword.
DeadLetterCount = Annotated[int, Field(ge=0), AfterValidator(fits_count_column)]


class AgentHeartbeat(BaseSchema):
    """Agent heartbeat payload.

    A count its column cannot hold is kept at the column's edge, a figure no
    agent can measure as none, and an over-long error cut: a refusal would cost
    the whole heartbeat, and with it the agent's liveness.
    """

    # Agent identifier
    agent_id: UUID = Field(..., description="Agent UUID from registration")
    features: AgentFeatures = Field(
        default_factory=list,
        description="What the agent can do that not every agent can "
        "(app.shared.agent_protocol.AGENT_FEATURES)",
    )

    # Timestamp
    timestamp: datetime = Field(
        ...,
        description=(
            "The agent's clock when it sent the heartbeat. Informational: the "
            "server stamps last_seen and the metric row with its own receipt time"
        ),
    )

    # Agent info
    hostname: PlainText | None = Field(
        None, max_length=255, description="Agent hostname"
    )
    ip_address: IpAddressText = Field(
        None, max_length=45, description="Agent IP address"
    )
    version: PlainText | None = Field(None, max_length=50, description="Agent version")
    uptime_seconds: ReportedCount | None = Field(
        None, description="Agent uptime in seconds"
    )
    status: AgentStatus = Field(
        AgentStatus.ONLINE, description="Agent status (online/degraded/offline)"
    )

    # Tags
    # Not a TagList: an approved agent's tags are ignored, and refusing the
    # whole heartbeat over them would stop its liveness. A pending agent's
    # tags are checked where they are stored (AgentCoreService).
    tags: list[StorableText] | None = Field(
        None,
        description=(
            "The agent's declared tags. Stored only while the agent is pending, "
            "as a suggestion for the admin; after approval tags are admin-managed"
        ),
    )

    # Check stats
    checks_total: ReportedCount = Field(0, description="Total checks configured")
    checks_active: ReportedCount = Field(0, description="Checks currently running")
    checks_executed_count: ReportedCount = Field(0, description="Total checks executed")
    checks_succeeded_count: ReportedCount = Field(
        0, description="Total successful checks"
    )
    checks_failed_count: ReportedCount = Field(0, description="Total failed checks")

    # Performance metrics
    cpu_percent: ReportedFigure = Field(None, description="CPU usage percentage")
    memory_mb: ReportedCount | None = Field(None, description="Memory usage in MB")
    queue_depth: ReportedCount = Field(0, description="Current result queue depth")
    queue_max_size: ReportedCount | None = Field(
        None, description="Max queue size since last heartbeat"
    )

    # Config state
    config_version: StorableText | None = Field(
        None, description="Last fetched config version"
    )
    baseline_checks_count: ReportedCount | None = Field(
        None, description="Number of baseline checks from config"
    )
    remote_checks_count: ReportedCount | None = Field(
        None, description="Number of remote checks from the server"
    )

    # Job queue stats (NEW)
    jobs_pending: ReportedCount = Field(0, description="Jobs in queue waiting to run")
    jobs_running: ReportedCount = Field(0, description="Jobs currently executing")
    jobs_completed_since_last: ReportedCount = Field(
        0, description="Jobs completed since last heartbeat"
    )
    jobs_failed_since_last: ReportedCount = Field(
        0, description="Jobs failed since last heartbeat"
    )
    running_job_ids: list[UUID] = Field(
        default_factory=list,
        max_length=1000,
        description="The jobs the agent has in hand: the answer names those of "
        "them no longer wanted (`cancelled_job_ids`)",
    )

    # Error tracking
    errors_since_last_heartbeat: ReportedCount = Field(
        0, description="Errors since last heartbeat"
    )
    warnings_since_last_heartbeat: ReportedCount = Field(
        0, description="Warnings since last heartbeat"
    )

    # Shutdown tracking
    is_shutdown: bool = Field(
        False, description="True if this is a final shutdown heartbeat"
    )
    agent_run_id: UUID | None = Field(
        None, description="Unique ID for this agent run session"
    )
    heartbeats_total: ReportedCount | None = Field(
        None, description="Total heartbeats sent during this session"
    )
    last_error_message: LastErrorText | None = Field(
        None, description="Last error message"
    )
    server_unreachable_count: ReportedCount = Field(
        0, description="Failed server connections"
    )

    # Reporter backlog metrics
    stored_reports_count: ReportedCount = Field(
        0, description="Number of stored reports waiting to send"
    )
    stored_reports_oldest_timestamp: ReportedFigure = Field(
        None, description="Timestamp of oldest stored report"
    )
    dead_letter_count: DeadLetterCount | None = Field(
        None,
        description="Report batches the agent dead-lettered after a permanent refusal",
    )
    dead_letters_ever: ReportedCount | None = Field(
        None,
        description="Those it ever dead-lettered, the ones it dropped at its cap too",
    )

    # Resource monitoring: detect subprocess/FD leaks
    open_file_descriptors: ReportedCount | None = Field(
        None, description="Number of open file descriptors"
    )
    fd_limit_soft: ReportedCount | None = Field(
        None, description="Soft limit for file descriptors (ulimit)"
    )
    fd_usage_percent: ReportedFigure = Field(
        None, description="FD usage percentage vs soft limit"
    )
    subprocess_count: ReportedCount | None = Field(
        None, description="Number of child subprocesses"
    )
    container_processes: ReportedCount | None = Field(
        None, description="Processes and threads the agent's container holds"
    )
    container_process_limit: ReportedCount | None = Field(
        None, description="The most its container may hold (pids_limit)"
    )
    container_memory_mb: ReportedCount | None = Field(
        None, description="Memory the agent's container holds, in MiB"
    )
    container_memory_limit_mb: ReportedCount | None = Field(
        None, description="The most memory its container may hold (mem_limit), in MiB"
    )

    server_watch: ReportedServerWatch = Field(
        None,
        description="How the agent watches the server, when it does. One that cannot "
        "be read is taken as none",
    )


class AgentHeartbeatResponse(BaseSchema):
    """Response to agent heartbeat."""

    status: Literal["ok"] = Field("ok", description="Response status")
    config_version: str | None = Field(None, description="Latest config version")
    heartbeat_interval: int = Field(60, description="Heartbeat interval in seconds")
    check_sync_interval: int = Field(60, description="Check sync interval in seconds")
    message: str | None = Field(None, description="Optional message to agent")
    agent_key_accepted: bool = Field(
        False,
        description=(
            "Whether the agent's own key authenticated this heartbeat. False "
            "when its pending credential (recovery secret) did: an approved "
            "agent then recovers a new key"
        ),
    )
    jobs: list[dict[str, Any]] = Field(
        default_factory=list, description="Pending jobs to execute"
    )
    cancelled_job_ids: list[UUID] = Field(
        default_factory=list,
        description=(
            "Those of the heartbeat's `running_job_ids` that were cancelled or "
            "deleted: the agent stops each and sends no result for it"
        ),
    )
    check_runs_waiting: bool = Field(
        False,
        description="Whether someone asked the agent to run a check: it takes the run "
        "from `/check-runs/claim`",
    )
    cannot_alert: list[str] | None = Field(
        None,
        description="For an agent that watches the server: why the server could tell "
        "nobody of an outage now, empty when it could, and null while it has only just "
        "started and does not know, or for any other agent",
    )
    approval_status: AgentApprovalStatus | None = Field(
        None,
        description="Agent approval status (pending/active/paused/disabled/rejected)",
    )

    # Reporter configuration
    report_interval: int | None = Field(
        None, description="Reporter batch send interval in seconds"
    )
    report_batch_size: int | None = Field(
        None, description="Reporter batch size (results per batch)"
    )
    report_max_files_per_batch: int | None = Field(
        None, description="Max stored reports to process per batch"
    )
    report_process_interval: int | None = Field(
        None, description="Interval for processing stored reports"
    )
    report_max_queue_size: int | None = Field(
        None, description="Maximum results queue size"
    )
    report_backpressure_threshold: float | None = Field(
        None, description="Backpressure threshold (0.0-1.0)"
    )

    # Performance tuning
    max_concurrent_checks: int | None = Field(
        None, description="Maximum concurrent checks"
    )
    watchdog_interval: int | None = Field(
        None, description="Watchdog check interval in seconds"
    )
    watchdog_stall_threshold: int | None = Field(
        None, description="Watchdog stall threshold count"
    )

    # Logging configuration
    log_level: str | None = Field(
        None, description="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)"
    )

    # Network protection
    block_private_networks: bool = Field(
        False,
        description=(
            "Whether the agent refuses private-network addresses when it connects "
            "(Settings > Security). It always refuses cloud-metadata addresses"
        ),
    )


@dataclass(frozen=True)
class AgentUrls:
    """Finished hrefs for one agent's row actions.

    Built here with `request.url_for`, so route knowledge lives in the router and
    the template just renders a string. A path spelled into a template can't be
    grepped when the route moves (fw.url_assembly_in_view).
    """

    force_reload: str
    edit_form: str
    runs: str
    import_export_form: str
    view_checks: str
    key_management_panel: str
    generate_key: str
    approve: str
    reject: str
    pause: str
    resume: str
    disable: str
    enable: str
    archive: str
    restore: str
    delete: str
    delete_impact: str
    update: str
    regenerate_key: str
    revoke_key: str


class PendingAgent(BaseSchema):
    """An agent awaiting approval: what an admin sees to decide."""

    id: UUID
    agent_name: str | None
    hostname: str | None
    ip_address: str | None
    version: str | None
    # What the agent chose at registration: a check placed by tag runs on it
    # from its approval.
    tags: list[str] | None = None
    selected_checks: int = Field(
        0, description="Enabled checks its name and tags select, run once approved"
    )
    first_seen: datetime


class PendingAgentRow(PendingAgent):
    """A pending agent as the agents page lists it, with its links."""

    urls: AgentUrls


class AgentMetricSample(BaseSchema):
    """One self-monitoring sample an agent reported, as the sparklines read it."""

    timestamp: datetime
    cpu_percent: ReportedFigure
    memory_mb: int | None
    queue_depth: int | None
    checks_executed: int | None
    open_file_descriptors: int | None
    subprocess_count: int | None
