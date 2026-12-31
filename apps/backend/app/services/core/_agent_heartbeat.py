"""What one heartbeat says, as the agent's row and as a point of its history."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.liveness import agent_offline
from app.crud.agent_run_crud import AgentRunCRUD
from app.crud.check_run_crud import CheckRunCRUD
from app.models.agent_metric_model import AgentMetric
from app.models.agent_model import Agent
from app.models.enum_model import AgentApprovalStatus, AgentRunState, AgentStatus
from app.schemas.agent_run_schema import RUNS_KEPT
from app.schemas.agent_schema import AgentHeartbeat
from app.schemas.base_schema import storable_tags
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent")

# What a heartbeat says of the agent's own store.
_STORED_FIGURES = frozenset(
    {
        "stored_reports_count",
        "stored_reports_oldest_timestamp",
        "dead_letter_count",
    }
)


def is_from_a_stopped_run(agent: Agent, heartbeat: AgentHeartbeat) -> bool:
    """Whether `heartbeat` was on its way when its run said it was stopping, and is
    read only now: that run is over, so it is no word that the agent runs. An agent
    from before a heartbeat named its run is never judged so."""
    return (
        agent.status == AgentStatus.OFFLINE
        and not heartbeat.is_shutdown
        and heartbeat.agent_run_id is not None
        and str(heartbeat.agent_run_id) == agent.agent_run_id
    )


# A heartbeat's uptime is measured this long before it arrives, at most.
_UPTIME_LAG = timedelta(seconds=10)


def _began(agent: Agent, heartbeat: AgentHeartbeat, received_at: datetime) -> datetime:
    """When the process that sent `heartbeat`, the first of its run, started, by the
    server's clock.

    No earlier than the agent's run before was last heard, or than the agent itself
    where none is known: an older agent takes its uptime from its host's clock, and one
    whose clock was put right after it started says a year."""
    earliest = agent.created_at if agent.agent_run_id is None else agent.last_seen
    began = received_at - timedelta(seconds=heartbeat.uptime_seconds or 0)
    return max(began, earliest)


async def record_run(
    db: AsyncSession, agent: Agent, heartbeat: AgentHeartbeat, received_at: datetime
) -> None:
    """Keep the agent's history of runs: the start of one in the first heartbeat that
    names it, and its end when it says that it is stopping or when another begins.
    The first heartbeat after the agent's status changed records its run as going on
    again (`hold_run` ended it). Any other heartbeat runs no statement. Called before
    the heartbeat is applied, with the agent's row held.

    An agent from before a heartbeat named its run names it only as it stops, so each
    of its runs is recorded then."""
    run_id = heartbeat.agent_run_id
    another = (str(run_id) if run_id else None) != agent.agent_run_id
    changed_since = (
        agent.status_changed_at is not None
        and agent.status_changed_at > agent.last_seen
    )
    if not another and not heartbeat.is_shutdown and not changed_since:
        return
    if another:
        await AgentRunCRUD.end_running(
            db, agent.id, AgentRunState.SILENT, agent.last_seen
        )
    if run_id is None:
        return
    await AgentRunCRUD.record(
        db,
        agent_id=agent.id,
        run_id=run_id,
        started_at=_began(agent, heartbeat, received_at),
        stopped_at=received_at if heartbeat.is_shutdown else None,
        now=received_at,
    )
    if another:
        await AgentRunCRUD.keep_newest(db, agent.id, RUNS_KEPT)


async def hold_run(db: AsyncSession, agent: Agent, now: datetime) -> None:
    """End the run of an agent about to be held out, whose heartbeats are refused from
    then on: silent when it had gone silent already, else nobody will know how it
    ended. Heard again as the same run, it goes on (`record_run`). Called with the
    agent's row held, in the transaction that holds the agent out."""
    state = AgentRunState.SILENT if agent_offline(agent, now) else AgentRunState.UNKNOWN
    await AgentRunCRUD.end_running(db, agent.id, state, agent.last_seen)


async def end_lost_runs(
    db: AsyncSession, agent: Agent, heartbeat: AgentHeartbeat, received_at: datetime
) -> None:
    """In the first heartbeat of a new process, fail the check runs its predecessor
    had in hand: nobody will answer them. Called before the heartbeat is applied, with
    the agent's row held. When this process began is never judged late, so a run
    handed to it before its first heartbeat was read is not taken for a lost one."""
    if (
        heartbeat.agent_run_id is None
        or agent.agent_run_id is None
        or str(heartbeat.agent_run_id) == agent.agent_run_id
        or heartbeat.uptime_seconds is None
    ):
        return
    await CheckRunCRUD.fail_begun_before(
        db,
        agent.id,
        _began(agent, heartbeat, received_at) - _UPTIME_LAG,
        received_at,
        "The agent restarted before it answered the run",
    )


def apply_heartbeat(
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
    # None from an agent that does not name its run: which it is, is not known.
    agent.agent_run_id = str(heartbeat.agent_run_id) if heartbeat.agent_run_id else None

    # Update agent fields from heartbeat
    if heartbeat.hostname:
        agent.hostname = heartbeat.hostname
    if heartbeat.ip_address:
        agent.ip_address = heartbeat.ip_address
    if heartbeat.version:
        agent.version = heartbeat.version
    # Always the latest word: an older version put back names none.
    agent.features = heartbeat.features
    agent.server_watch = (
        heartbeat.server_watch.model_dump(mode="json")
        if heartbeat.server_watch
        else None
    )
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
    # An agent that cannot read its store leaves these out, and an older one's stop
    # says 0 stored, and no dead-letter count, whatever it holds: what was known stays.
    if _STORED_FIGURES & heartbeat.model_fields_set and not (
        heartbeat.is_shutdown and heartbeat.dead_letter_count is None
    ):
        agent.stored_reports_count = heartbeat.stored_reports_count
        known, said = agent.dead_letters_ever, heartbeat.dead_letters_ever
        if known is None or said is None:
            # An older agent's heartbeat, or the first that says how many there ever
            # were: what it holds, which stays the same once it is at its cap.
            known, said = agent.dead_letter_count, heartbeat.dead_letter_count
        # The first count it ever gives says nothing of when they were refused.
        if known is not None and said is not None and said > known:
            agent.dead_letters_grew_at = received_at
        agent.stored_reports_oldest_timestamp = (
            heartbeat.stored_reports_oldest_timestamp
        )
        agent.dead_letter_count = heartbeat.dead_letter_count
        agent.dead_letters_ever = heartbeat.dead_letters_ever

    # Update resource monitoring fields
    agent.open_file_descriptors = heartbeat.open_file_descriptors
    agent.fd_limit_soft = heartbeat.fd_limit_soft
    agent.fd_usage_percent = heartbeat.fd_usage_percent
    agent.subprocess_count = heartbeat.subprocess_count
    agent.container_processes = heartbeat.container_processes
    agent.container_process_limit = heartbeat.container_process_limit
    agent.container_memory_mb = heartbeat.container_memory_mb
    agent.container_memory_limit_mb = heartbeat.container_memory_limit_mb


def heartbeat_metric(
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


def show_heartbeat(
    agent: Agent, metric: AgentMetric, heartbeat: AgentHeartbeat
) -> None:
    """The heartbeat on /metrics, at once."""
    try:
        MetricsCollectorCoreService.update_agent_status(agent)
        MetricsCollectorCoreService.update_agent_metrics(metric, agent)
        MetricsCollectorCoreService.show_container_processes(
            agent, heartbeat.container_processes, heartbeat.container_process_limit
        )
        MetricsCollectorCoreService.count_agent_errors(metric, agent)
    # swallowed-exceptions: metrics are downstream of ingestion: a Prometheus
    # update must not reject the agent's heartbeat.
    except Exception:
        logger.exception("Error updating Prometheus metrics")
