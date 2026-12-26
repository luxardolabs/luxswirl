"""Shared context builder for the maintenance job_status partial.

Six call sites across three routers and three view services render the same
partial after enqueueing a maintenance job. They share this builder so the
polling URL is resolved from the route name in exactly one place.
"""

from typing import Any

from fastapi import Request

from app.models.enum_model import MaintenanceJobStatus, UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.maintenance_job_schema import MaintenanceJobResponse


def build_job_status_context(
    request: Request, current_user: AuthedUser | None, job: MaintenanceJobResponse
) -> dict[str, Any]:
    """Context for partials/maintenance/job_status.html.

    Args:
        request: Request, for reversing the polling route name into a URL.
        current_user: Authenticated user, or None for unauthenticated renders.
        job: The maintenance job being polled.

    Returns:
        Template context including the finished polling href, and the cancel
        href with whether to offer it: a queued job, to its owner (an editor or
        admin) or an admin. The core judges the cancel again when it is sent.
        A finished job that failed or skipped entries, or has an error to tell, is
        `job_incomplete`: the partial shows its counts and `job_errors`, and never
        has the page reloaded over them. `job_not_linked` is an import's checks that
        were made or changed without the parent their entry names.
    """
    may_cancel = (
        current_user is not None
        and job.status == MaintenanceJobStatus.QUEUED
        and (
            current_user.role == UserRole.ADMIN
            or (
                current_user.role == UserRole.EDITOR and current_user.id == job.owner_id
            )
        )
    )
    progress = job.progress or {}
    errors = progress.get("errors") or []
    failed = progress.get("failure_count") or 0
    not_linked = progress.get("parent_not_linked") or []
    return {
        "request": request,
        "current_user": current_user,
        "job": job,
        # .path, not str(): url_for returns an absolute url from the request's
        # scheme/host, which behind TLS-terminating nginx can emit http:// into
        # an https:// page.
        "job_status_url": request.url_for(
            "maintenance_jobs.status", job_id=job.id
        ).path,
        "job_incomplete": bool(
            failed or errors or not_linked or progress.get("skipped")
        ),
        "job_errors": errors,
        "job_errors_cut": 1 < len(errors) < failed,
        "job_not_linked": not_linked,
        "job_not_linked_cut": len(not_linked)
        < (progress.get("parent_not_linked_count") or 0),
        "can_cancel": may_cancel,
        "job_cancel_url": request.url_for(
            "maintenance_jobs.cancel", job_id=job.id
        ).path,
    }
