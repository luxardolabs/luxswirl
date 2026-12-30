"""Handler for bulk_check_modify maintenance jobs.

job.params expects {
    "check_ids": ["uuid", ...],
    "update_fields": {...},           # CheckUpdate fields (interval, timeout, etc.)
    "new_agent_id": "uuid" | None,    # reassign to another agent
    "alert_id": "uuid" | "__clear__" | None,
    "add_tags": ["tag", ...],         # absent: none
    "remove_tags": ["tag", ...],      # absent: none
}.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.background.maintenance_handlers._bulk_outcome import finish
from app.background.maintenance_handlers._job_owner import (
    acts_as_admin,
    require_owner_may_edit,
)
from app.background.maintenance_worker import JobFailed
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.check_bulk_run_core_service import CheckBulkRunCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.maintenance.bulk_check_modify")


async def handle(db: AsyncSession, job: MaintenanceJob) -> None:
    check_ids = job.params.get("check_ids") or []
    if not check_ids:
        logger.info("bulk_check_modify with empty check_ids — nothing to do")
        return
    await require_owner_may_edit(db, job)

    logger.info(
        "Bulk modifying checks",
        extra={"count": len(check_ids), "job_id": str(job.id)},
    )
    result = await CheckBulkRunCoreService.run_modify(
        db, job.params, actor_is_admin=await acts_as_admin(db, job)
    )
    # An alert deleted since the job was queued is reported beside the changes made;
    # when it was all the job asked, nothing was changed.
    asked = ("update_fields", "new_agent_id", "add_tags", "remove_tags")
    if result["alert_error"] and not any(job.params.get(each) for each in asked):
        raise JobFailed(result["alert_error"])

    logger.info(
        "Bulk modify complete",
        extra={
            "success_count": result["success_count"],
            "failure_count": result["failure_count"],
            "job_id": str(job.id),
        },
    )
    await finish(db, job, "Modified", result)
