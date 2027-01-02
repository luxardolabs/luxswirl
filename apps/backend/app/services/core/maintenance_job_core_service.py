"""MaintenanceJobCoreService — business logic for backend-internal maintenance jobs.

Web routes call `enqueue()` and `get_by_id()`. The worker calls `claim_next()`,
`mark_running/done/failed()`. Cleanup task calls `mark_interrupted_on_restart()`
and `delete_old_terminal()`.
"""

import re
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AuthorizationException,
    DatabaseException,
    DuplicateResourceException,
    MaintenanceJobQueuedException,
    MaintenanceJobStartedException,
    MaintenanceTargetBusyException,
    NotFoundException,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.maintenance_job_crud import MaintenanceJobCRUD
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.user_core_service import UserCoreService
from app.shared.credential_mask import mask_credentials
from app.shared.log_redaction import scrub_text
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.maintenance_job")

# The params key holding whether the request that queued a job could act on a
# synthetic check (`MaintenanceJobCoreService.enqueue`'s `actor_is_admin`).
ACTOR_IS_ADMIN = "actor_is_admin"

# The error a cancelled job is failed with: a cancel is a failure before the
# job ran, so API v1's statuses (queued, running, done, failed) hold it.
CANCELLED_ERROR = "Cancelled before it ran"

# How a refusal names each kind of job ("A status page delete of this target is
# already queued").
_KIND_DESCRIPTIONS: dict[str, str] = {
    MaintenanceJobKind.AGENT_DELETE: "agent delete",
    MaintenanceJobKind.STATUS_PAGE_DELETE: "status page delete",
    MaintenanceJobKind.BULK_CHECK_DELETE: "bulk delete",
    MaintenanceJobKind.BULK_CHECK_TOGGLE: "bulk enable or disable",
    MaintenanceJobKind.BULK_CHECK_MODIFY: "bulk change",
    MaintenanceJobKind.BULK_CHECK_IMPORT: "check import",
    MaintenanceJobKind.BULK_CHECK_CREATE: "bulk create",
}

# Where a SQLAlchemy error's text starts its statement and parameters.
_SQL_DETAIL = re.compile(r"\[SQL: |\[parameters: ")


class MaintenanceJobCoreService:
    @staticmethod
    @spanned(ids=("job_id",))
    async def get_by_id(db: AsyncSession, job_id: UUID) -> MaintenanceJobResponse:
        job = await MaintenanceJobCRUD.get_by_id(db, job_id)
        if job is None:
            raise NotFoundException(f"Maintenance job {job_id} not found")
        return MaintenanceJobResponse.model_validate(job)

    @staticmethod
    @spanned()
    async def enqueue(
        db: AsyncSession,
        *,
        kind: MaintenanceJobKind | str,
        target_id: UUID | None,
        params: dict[str, Any] | None = None,
        owner_id: UUID | None = None,
        actor_is_admin: bool | None = None,
    ) -> MaintenanceJobResponse:
        """Insert an intent row, idempotently for its owner.

        The partial unique index ``(kind, target_id) WHERE status IN (queued,
        running)`` lets the INSERT use ON CONFLICT DO NOTHING, so a double-click
        or a race both collapse to the single inflight row — the DB enforces it,
        no catch and no rollback here. That row is answered only to its own
        owner: a request never rides on another user's job, whose owner could
        cancel it, so another user's request is refused, naming the job, until
        it ends. When the in-flight job ends between the conflict and its read,
        the insert is tried once more.

        `actor_is_admin`, for a job that may reach a synthetic check, is whether
        the request could act on one (an admin by the web; an admin's token
        holding `checks:admin` by the API). It is stored in the job's params:
        the job runs later, without the request, and acts on a synthetic check
        only when it is set (see `maintenance_handlers/_job_owner.py`).

        Raises:
            MaintenanceJobQueuedException: another user's job for the same
                target is queued or running.
            MaintenanceTargetBusyException: jobs for the target kept starting
                and ending as this one was queued; nothing was queued.
            DuplicateResourceException: an inflight job for the same target was
                queued with a different `actor_is_admin`; two requests that may
                do different things are never one job.
        """
        kind_value = kind.value if isinstance(kind, MaintenanceJobKind) else kind
        if actor_is_admin is not None:
            params = {**(params or {}), ACTOR_IS_ADMIN: actor_is_admin}

        existing = None
        for _ in range(2):
            job = await MaintenanceJobCRUD.insert(
                db,
                kind=kind_value,
                target_id=target_id,
                params=params,
                owner_id=owner_id,
            )
            if job is not None:
                logger.info(
                    "Maintenance job enqueued",
                    extra={
                        "job_id": str(job.id),
                        "kind": kind_value,
                        "target_id": str(target_id) if target_id else None,
                        "owner_id": str(owner_id) if owner_id else None,
                    },
                )
                return MaintenanceJobResponse.model_validate(job)

            # No row inserted → an inflight job already exists for this target.
            # (A NULL target_id never conflicts, so target_id is non-None here.)
            assert target_id is not None
            existing = await MaintenanceJobCRUD.get_inflight_for_target(
                db, kind_value, target_id
            )
            if existing is not None:
                break
        if existing is None:
            raise MaintenanceTargetBusyException()
        if existing.owner_id != owner_id:
            raise MaintenanceJobQueuedException(
                _KIND_DESCRIPTIONS.get(kind_value, "job"),
                existing.id,
            )
        if actor_is_admin is not None:
            try:
                queued = await MaintenanceJobCRUD.get_params(db, existing.id) or {}
            except DatabaseException as unreadable:
                record_exception_in_span(unreadable)
                # The rights it was queued with sit in its params, which the
                # configured key cannot read: refused, as a job with other
                # rights is, rather than a 500.
                raise DuplicateResourceException(
                    f"This is already queued (job {existing.id}), and that job "
                    "cannot be read with the configured key; its owner or an "
                    "admin can cancel it",
                    details={"job_id": str(existing.id)},
                ) from unreadable
            if queued.get(ACTOR_IS_ADMIN) is not actor_is_admin:
                raise DuplicateResourceException(
                    "This is already queued by a request with other rights over "
                    "synthetic checks; try again once that job has finished"
                )
        logger.info(
            "Maintenance job already inflight — returning existing",
            extra={
                "job_id": str(existing.id),
                "kind": kind_value,
                "target_id": str(target_id),
            },
        )
        return MaintenanceJobResponse.model_validate(existing)

    @staticmethod
    @spanned(ids=("job_id",))
    async def cancel(
        db: AsyncSession, job_id: UUID, actor_id: UUID, *, actor_is_admin: bool
    ) -> MaintenanceJobResponse:
        """Cancel a queued job, for its owner or an admin.

        A cancelled job is `failed` with the error `CANCELLED_ERROR`, so it
        reads as every other job that ended without running. Only a queued job
        is cancelled: a running one commits its entries as it
        goes, so stopping it would leave it half applied. The cancel is one
        conditional update, so it and the worker's claim never both win (see
        `MaintenanceJobCRUD.cancel_queued`). The actor is judged as they are
        now: an active editor who owns the job, or, for another user's job, an
        admin's request (`actor_is_admin`: the web's role, the token's
        `checks:admin` by the API and MCP, as every admin write takes it) by a
        user who is still an active admin. An admin's "Read and write" token is
        refused another user's job, as an editor is.

        Raises:
            NotFoundException: There is no such job.
            AuthorizationException: The actor is neither the job's owner (an
                active editor or admin) nor an active admin whose request may
                act as one (`actor_is_admin`).
            MaintenanceJobStartedException: The job is running or finished.

        A cancel of a job already cancelled (a retry, a double-click, two
        admins at once) answers the cancelled job again: it never ran, so it
        is never reported as started.
        """
        job = await MaintenanceJobCRUD.get_by_id(db, job_id)
        if job is None:
            raise NotFoundException(f"Maintenance job {job_id} not found")
        may_cancel = (
            await UserCoreService.is_active_editor(db, actor_id)
            if job.owner_id == actor_id
            else actor_is_admin and await UserCoreService.is_active_admin(db, actor_id)
        )
        if not may_cancel:
            raise AuthorizationException(
                "Only the job's owner or an admin can cancel it"
            )
        changed = await MaintenanceJobCRUD.cancel_queued(db, job_id, CANCELLED_ERROR)
        cancelled = await MaintenanceJobCRUD.get_by_id(db, job_id)
        if cancelled is None:
            raise NotFoundException(f"Maintenance job {job_id} not found")
        if not changed:
            if (
                cancelled.status == MaintenanceJobStatus.FAILED
                and cancelled.error == CANCELLED_ERROR
                and cancelled.started_at is None
            ):
                return MaintenanceJobResponse.model_validate(cancelled)
            raise MaintenanceJobStartedException(job_id)
        logger.info(
            "Maintenance job cancelled",
            extra={
                "job_id": str(job_id),
                "kind": cancelled.kind,
                "actor_id": str(actor_id),
            },
        )
        return MaintenanceJobResponse.model_validate(cancelled)

    @staticmethod
    @spanned()
    async def claim_next(db: AsyncSession) -> UUID | None:
        return await MaintenanceJobCRUD.claim_next(db)

    @staticmethod
    @spanned(ids=("job_id",))
    async def mark_running(db: AsyncSession, job_id: UUID) -> MaintenanceJob | None:
        return await MaintenanceJobCRUD.mark_running(db, job_id)

    @staticmethod
    @spanned(ids=("job_id",))
    async def mark_done(db: AsyncSession, job_id: UUID) -> None:
        await MaintenanceJobCRUD.mark_done(db, job_id)

    @staticmethod
    def readable_error(error: str) -> str:
        """`error` as anyone who polls a job may read it.

        A database error's text carries the statement and its parameters (a
        check's target or script among them): those are cut, and any
        credential left is masked, by the log scrub and by the console's own
        mask (a token or secret in a query string among them). A character
        neither the database nor JSON holds (a NUL, a lone surrogate: an
        import's entry can be named with one) reads as `?`. The full error is
        in the worker's log.
        """
        error = error.replace("\x00", "?").encode("utf-8", "replace").decode()
        return mask_credentials(
            scrub_text(_SQL_DETAIL.split(error, maxsplit=1)[0].strip())
        )

    @staticmethod
    @spanned(ids=("job_id",))
    async def mark_failed(db: AsyncSession, job_id: UUID, error: str) -> None:
        """Fail the job with `error` as anyone who polls it may read it."""
        summary = MaintenanceJobCoreService.readable_error(error)
        await MaintenanceJobCRUD.mark_failed(db, job_id, summary or "Job failed")

    @staticmethod
    @spanned(ids=("job_id",))
    async def update_progress(
        db: AsyncSession, job_id: UUID, progress: dict[str, Any]
    ) -> None:
        await MaintenanceJobCRUD.update_progress(db, job_id, progress)

    @staticmethod
    @spanned()
    async def mark_interrupted_on_restart(db: AsyncSession) -> int:
        count = await MaintenanceJobCRUD.mark_interrupted_on_restart(db)
        if count:
            logger.warning(
                "Marked maintenance jobs as interrupted",
                extra={"count": count},
            )
        return count

    @staticmethod
    @spanned(ids=("job_id",))
    async def mark_claim_interrupted(
        db: AsyncSession, job_id: UUID, started_at: datetime
    ) -> None:
        """Fail the job a worker claimed at `started_at` and whose outcome it could
        not record, if it still reads as running under that claim."""
        if await MaintenanceJobCRUD.mark_claim_interrupted(db, job_id, started_at):
            logger.warning(
                "Marked a maintenance job as interrupted",
                extra={"job_id": str(job_id)},
            )

    @staticmethod
    @spanned()
    async def delete_old_terminal(db: AsyncSession, cutoff: datetime) -> int:
        return await MaintenanceJobCRUD.delete_old_terminal(db, cutoff)
