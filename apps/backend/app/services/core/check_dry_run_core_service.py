"""
Check dry run core service - what a bulk action or an import would do, told and undone.

A dry run is the real one: the request is judged by the function that judges it before
it runs or is queued, then what the request or its job does is done, by the same code,
inside a savepoint that is always rolled back. Every row it wrote is gone with it, and
every lock it took is given back. Only a delete's cascade through the results is left
out, which says nothing and is long.

It runs in the request, so it waits for a lock another write holds as long as any
request does, and answers busy (409) past that. It answers so too when a write waits
for a row it holds itself (`DryRunCRUD.give_way`), and ends within a request's time.
"""

from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationException
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.dry_run_crud import DryRunCRUD
from app.models.enum_model import BulkCheckOutcome, ImportMode
from app.schemas.admin_check_schema import (
    BULK_MAX,
    AdminBulkChecks,
    AdminBulkCreate,
    AdminBulkModify,
    AdminCheckImport,
    BulkCheckResult,
    DryRunCheck,
    DryRunOutcome,
)
from app.services.core._check_bulk_delete import delete_none
from app.services.core.admin_check_core_service import AdminCheckCoreService
from app.services.core.check_bulk_run_core_service import CheckBulkRunCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.check_dry_run")

# The most checks a dry run judges one by one: they are judged in the request, which a
# proxy gives about a minute.
DRY_RUN_MAX = 1_000

_IMPORTED: dict[str, DryRunOutcome] = {
    "created": "create",
    "updated": "update",
    "skipped": "skip",
}


def _require_judged_in_time(count: int) -> None:
    """Refuse a dry run of more checks than a request has the time to judge.

    Raises:
        ValidationException: It says how many it takes.
    """
    if count > DRY_RUN_MAX:
        raise ValidationException(
            f"A dry run judges at most {DRY_RUN_MAX:,} checks at once; this has "
            f"{count:,}. Send them in parts, or without dry_run"
        )


def _told(
    result: dict[str, Any],
    checks: Iterable[DryRunCheck],
    *,
    listed: int,
    skipped: int = 0,
) -> BulkCheckResult:
    """`result`'s counts and errors as anyone who polls its job may read them, with the
    first `listed` of `checks`, the refused ones first."""
    first = sorted(
        checks, key=lambda check: (check.outcome != "refuse", not check.reason)
    )
    readable = MaintenanceJobCoreService.readable_error
    return BulkCheckResult(
        success_count=result["success_count"],
        failure_count=result["failure_count"],
        errors=[readable(error) for error in result["errors"]],
        dry_run=True,
        skipped_count=skipped,
        moved_up_count=result.get("moved_up", 0),
        checks=[
            check.model_copy(update={"reason": readable(check.reason)})
            if check.reason
            else check
            for check in first[:listed]
        ],
        not_listed_count=max(0, len(first) - listed),
    )


class CheckDryRunCoreService:
    """Judge a bulk action or an import, and change nothing. Each takes how many checks
    to list (`listed`); its counts are whole."""

    @staticmethod
    @asynccontextmanager
    async def _undone(db: AsyncSession, action: str) -> AsyncGenerator[None]:
        # The code that runs logs each change as it makes it.
        logger.info(
            "Dry run: what is logged until it ends is undone", extra={"action": action}
        )
        try:
            async with DryRunCRUD.undone(db):
                yield
        finally:
            logger.info("Dry run ended, nothing changed", extra={"action": action})

    @staticmethod
    @spanned()
    async def _changed(
        db: AsyncSession, check_ids: Sequence[UUID], outcome: DryRunOutcome
    ) -> list[DryRunCheck]:
        """`check_ids` by name, each with `outcome`."""
        names = await CheckDependencyCRUD.names_of(db, check_ids)
        return [
            DryRunCheck(
                check_id=check_id, name=names[check_id], outcome=outcome, reason=None
            )
            for check_id in check_ids
            if check_id in names
        ]

    @staticmethod
    @spanned()
    async def set_enabled(
        db: AsyncSession,
        data: AdminBulkChecks,
        *,
        enabled: bool,
        actor_is_admin: bool,
        listed: int = BULK_MAX,
    ) -> BulkCheckResult:
        """What `AdminCheckCoreService.bulk_set_enabled` would do."""
        outcome: DryRunOutcome = "enable" if enabled else "disable"
        async with CheckDryRunCoreService._undone(db, outcome):
            ids = await AdminCheckCoreService.judged_selection(
                db, data, actor_is_admin=actor_is_admin
            )
            result = await CheckCoreService.bulk_set_enabled(
                db, ids, enabled=enabled, actor_is_admin=actor_is_admin
            )
        checks = await CheckDryRunCoreService._changed(
            db, result["changed_ids"], outcome
        )
        return _told(result, checks, listed=listed)

    @staticmethod
    @spanned()
    async def delete(
        db: AsyncSession,
        data: AdminBulkChecks,
        *,
        actor_is_admin: bool,
        listed: int = BULK_MAX,
    ) -> BulkCheckResult:
        """What `AdminCheckCoreService.enqueue_bulk_delete`'s job would do."""
        async with CheckDryRunCoreService._undone(db, "delete"):
            ids = await AdminCheckCoreService.judge_bulk_delete(
                db, data, actor_is_admin=actor_is_admin
            )
            result = await CheckCoreService.bulk_delete(
                db, ids, actor_is_admin=actor_is_admin, delete=delete_none
            )
        checks = await CheckDryRunCoreService._changed(
            db, result["changed_ids"], "delete"
        )
        return _told(result, checks, listed=listed)

    @staticmethod
    @spanned()
    async def modify(
        db: AsyncSession,
        data: AdminBulkModify,
        *,
        actor_is_admin: bool,
        listed: int = BULK_MAX,
    ) -> BulkCheckResult:
        """What `AdminCheckCoreService.enqueue_bulk_modify`'s job would do.

        Raises:
            ValidationException: More checks than a request can judge
        """
        async with CheckDryRunCoreService._undone(db, "update"):
            params = await AdminCheckCoreService.judge_bulk_modify(
                db, data, actor_is_admin=actor_is_admin
            )
            _require_judged_in_time(len(params["check_ids"]))
            result = await CheckBulkRunCoreService.run_modify(
                db, params, actor_is_admin=actor_is_admin
            )
        refused = dict(result["refused"])
        names = await CheckDependencyCRUD.names_of(db, list(refused))
        checks = [
            DryRunCheck(
                check_id=check_id,
                name=names.get(check_id, str(check_id)),
                outcome="refuse",
                reason=reason,
            )
            for check_id, reason in refused.items()
        ] + await CheckDryRunCoreService._changed(db, result["changed_ids"], "update")
        return _told(result, checks, listed=listed)

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession, data: AdminBulkCreate, *, listed: int = BULK_MAX
    ) -> BulkCheckResult:
        """What `CheckTransferCoreService.enqueue_bulk_create`'s job would do.

        Raises:
            ValidationException: More URLs than a request can judge
        """
        _require_judged_in_time(len(data.items))
        async with CheckDryRunCoreService._undone(db, "create"):
            result = await CheckBulkRunCoreService.run_create(
                db,
                await CheckTransferCoreService.judge_bulk_create(
                    db, data.agent_id, data.items, data.alert_ids
                ),
                in_request=True,
            )
        checks = [
            DryRunCheck(
                check_id=None,
                name=entry.display_name or f"Entry {number}",
                outcome=(
                    "create" if entry.status == BulkCheckOutcome.SUCCESS else "refuse"
                ),
                reason=entry.error,
            )
            for number, entry in result["results"].items()
        ]
        return _told(result, checks, listed=listed)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def import_checks(
        db: AsyncSession,
        agent_id: UUID,
        data: AdminCheckImport,
        *,
        listed: int = BULK_MAX,
    ) -> BulkCheckResult:
        """What `CheckTransferCoreService.enqueue_import_checks`' job would do, for an
        admin, whose alone an import is.

        Raises:
            ValidationException: More entries than a request can judge
        """
        _require_judged_in_time(len(data.checks))
        async with CheckDryRunCoreService._undone(db, "import"):
            params = await CheckTransferCoreService.judge_import_checks(
                db, agent_id, data.mode, data.checks
            )
            ids = await CheckCRUD.ids_by_name(db, agent_id)
            result = await CheckTransferCoreService.bulk_import_checks(
                db,
                agent_id,
                params["checks"],
                overwrite=data.mode == ImportMode.REPLACE,
                actor_is_admin=True,
                in_request=True,
            )
        unlinked = {each["check"]: each["error"] for each in result["not_linked"]}
        checks = [
            DryRunCheck(
                check_id=ids.get(error["check"]),
                name=error["check"],
                outcome="refuse",
                reason=error["error"],
            )
            for error in result["errors"]
        ] + [
            DryRunCheck(
                check_id=ids.get(name),
                name=name,
                outcome=_IMPORTED[outcome],
                reason=unlinked.get(name),
            )
            for name, outcome in result["outcomes"]
        ]
        counts = {
            "success_count": result["created"] + result["updated"],
            "failure_count": len(result["errors"]),
            "errors": [f"{e['check']}: {e['error']}" for e in result["errors"]],
        }
        return _told(counts, checks, listed=listed, skipped=result["skipped"])
