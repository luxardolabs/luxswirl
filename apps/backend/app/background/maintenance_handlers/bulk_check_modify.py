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

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.background.maintenance_handlers._bulk_outcome import assign_alert, finish
from app.background.maintenance_handlers._job_owner import (
    acts_as_admin,
    require_owner_may_edit,
)
from app.background.maintenance_worker import JobFailed
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.check_schema import CheckUpdate
from app.schemas.check_tag_edit_schema import TagEdit
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.maintenance.bulk_check_modify")


async def handle(db: AsyncSession, job: MaintenanceJob) -> None:
    raw_ids = job.params.get("check_ids") or []
    update_fields = job.params.get("update_fields") or {}
    new_agent_id = job.params.get("new_agent_id")
    alert_id = job.params.get("alert_id")

    if not raw_ids:
        logger.info("bulk_check_modify with empty check_ids — nothing to do")
        return

    check_ids = [UUID(c) if isinstance(c, str) else c for c in raw_ids]
    await require_owner_may_edit(db, job)

    logger.info(
        "Bulk modifying checks",
        extra={"count": len(check_ids), "job_id": str(job.id)},
    )

    update_data = CheckUpdate(**update_fields)
    tag_edit = TagEdit(
        tuple(job.params.get("add_tags") or ()),
        tuple(job.params.get("remove_tags") or ()),
    )
    result = await CheckCoreService.bulk_modify(
        db=db,
        check_ids=check_ids,
        update_data=update_data,
        new_agent_id=UUID(new_agent_id) if new_agent_id else None,
        actor_is_admin=await acts_as_admin(db, job),
        tag_edit=tag_edit,
    )

    # Alerts go on the checks the modify changed: never on one it refused.
    # One deleted since the job was queued is reported beside the changes made; when
    # it was all the job asked, nothing was changed.
    changed = result["changed_ids"]
    if alert_id and changed:
        if alert_id == "__clear__":
            await AlertCoreService.bulk_clear_from_checks(db, changed)
        else:
            error = await assign_alert(db, UUID(alert_id), changed)
            if error and not (update_fields or new_agent_id or tag_edit):
                raise JobFailed(error)
            if error:
                result["errors"].append(error)

    logger.info(
        "Bulk modify complete",
        extra={
            "success_count": result["success_count"],
            "failure_count": result["failure_count"],
            "job_id": str(job.id),
        },
    )
    await finish(db, job, "Modified", result)
