"""Handler for bulk_check_create maintenance jobs.

job.params expects {
    "agent_id": "uuid",
    "requests": [BulkCheckCreateRequest dict, ...],
    "alert_ids": ["uuid", ...] | [],
    "switched_off_alert_ids": ["uuid", ...] | [],  (global alerts, optional)
}.

The job runs for its owner only while they may still edit, and keeps what it
made (counts and first errors) on the job.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.background.maintenance_handlers._bulk_outcome import finish
from app.background.maintenance_handlers._job_owner import require_owner_may_edit
from app.core.exceptions import AgentNotFoundException, ValidationException
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core._check_bulk_run import run_create
from app.shared.logger import get_logger

logger = get_logger("luxswirl.maintenance.bulk_check_create")


async def handle(db: AsyncSession, job: MaintenanceJob) -> None:
    raw_requests = job.params.get("requests") or []

    if not job.params.get("agent_id"):
        raise ValueError("bulk_check_create job requires params.agent_id")
    if not raw_requests:
        logger.info("bulk_check_create with empty requests — nothing to do")
        return

    await require_owner_may_edit(db, job)

    logger.info(
        "Bulk creating checks",
        extra={
            "agent_id": str(job.params["agent_id"]),
            "count": len(raw_requests),
            "job_id": str(job.id),
        },
    )
    try:
        result = await run_create(db, job.params)
    except (AgentNotFoundException, ValidationException) as e:
        # The agent is gone or takes no checks: every entry failed.
        reason = (
            "The agent no longer exists"
            if isinstance(e, AgentNotFoundException)
            else e.message
        )
        result = {
            "success_count": 0,
            "failure_count": len(raw_requests),
            "errors": [f"{reason}; nothing was created"],
        }
    logger.info(
        "Bulk create complete",
        extra={
            "succeeded": result["success_count"],
            "failed": result["failure_count"],
            "job_id": str(job.id),
        },
    )
    await finish(db, job, "Created", result)
