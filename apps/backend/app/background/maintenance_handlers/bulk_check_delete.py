"""Handler for bulk_check_delete maintenance jobs.

job.params expects {"check_ids": ["uuid", ...]}.

Delegates to CheckCoreService.bulk_delete so the cascade through
check_results AND the business invariant — bumping each affected agent's
checks_updated_at to trigger a config reload — both run. Deleting through
CheckCRUD alone would skip that bump, and the agent would keep running the
deleted checks until an unrelated config change.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.background.maintenance_handlers._bulk_outcome import finish
from app.background.maintenance_handlers._job_owner import (
    acts_as_admin,
    require_owner_may_edit,
)
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.check_core_service import CheckCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.maintenance.bulk_check_delete")


async def handle(db: AsyncSession, job: MaintenanceJob) -> None:
    raw_ids = job.params.get("check_ids") or []
    if not raw_ids:
        logger.info("bulk_check_delete with empty check_ids — nothing to do")
        return
    check_ids = [UUID(c) if isinstance(c, str) else c for c in raw_ids]
    await require_owner_may_edit(db, job)
    logger.info(
        "Bulk deleting checks (cascade)",
        extra={"count": len(check_ids), "job_id": str(job.id)},
    )
    result = await CheckCoreService.bulk_delete(
        db,
        check_ids,
        actor_is_admin=await acts_as_admin(db, job),
    )
    logger.info(
        "Bulk deleted checks",
        extra={
            "success_count": result["success_count"],
            "failure_count": result["failure_count"],
            "job_id": str(job.id),
        },
    )
    # The core reports a failed statement as failures rather than raising (its
    # savepoint keeps the session usable), so a job that changed nothing fails
    # itself, or the worker would finalise it as done. A partial result (some
    # checks already gone) completes; either way its counts are kept.
    await finish(db, job, "Deleted", result)
