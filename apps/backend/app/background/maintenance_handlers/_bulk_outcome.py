"""What a bulk check job keeps when it has run.

Its outcome (counts and first errors) is kept on the job for whoever polls
it, whether the job is done or failed.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.background.maintenance_worker import JobFailed
from app.core.exceptions import NotFoundException
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService

# The most per-check errors a job keeps; the counts are always whole.
_ERRORS_KEPT = 50


async def assign_alert(
    db: AsyncSession, alert_id: UUID, check_ids: list[UUID]
) -> str | None:
    """Put the alert on the checks; the error to report when it was deleted after
    the job was queued, which is no reason to undo what the job did."""
    try:
        await AlertCoreService.get_alert_by_id(db, alert_id)
    except NotFoundException:
        return f"Alert {alert_id} no longer exists; it was not assigned"
    await AlertCoreService.bulk_assign_to_checks(db, alert_id, check_ids)
    return None


async def finish(
    db: AsyncSession,
    job: MaintenanceJob,
    verb: str,
    result: dict[str, Any],
) -> None:
    """Keep `result`'s counts and first errors as the job's progress.

    `verb` names what was done to a check ("Deleted", "Enabled", ...). A job
    that changed no check and failed some fails, its progress kept beside the
    failure.
    """
    done = result["success_count"]
    failed = result["failure_count"]
    total = done + failed
    message = f"{verb} {done} of {total} check(s)"
    if failed:
        message += f"; {failed} failed"
    moved_up = result.get("moved_up")
    if moved_up:
        message += f"; {moved_up} dependent(s) moved up"
    progress = {
        "message": message,
        "processed": total,
        "total": total,
        "success_count": done,
        "failure_count": failed,
        "errors": [
            MaintenanceJobCoreService.readable_error(e)
            for e in result["errors"][:_ERRORS_KEPT]
        ],
    }
    if moved_up is not None:
        progress["moved_up_count"] = moved_up
    if done == 0 and failed:
        raise JobFailed("; ".join(progress["errors"]), progress)
    await MaintenanceJobCoreService.update_progress(db, job.id, progress)
