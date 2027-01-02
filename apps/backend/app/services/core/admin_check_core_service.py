"""
Admin check core service - checks as the admin API serves them.

Each read takes the caller's role. Each write that can reach a synthetic check
takes `actor_is_admin`, the principal's (`ApiPrincipal.actor_is_admin`: an
admin whose token grants `checks:admin`), and goes through CheckCoreService,
which refuses a synthetic check to anyone else and every address the SSRF
policy refuses. A viewer is shown a check through `mask_credentials` in
`target`, `connection_string`, a database check's `query` (SQL can carry a
connection string, as dblink does), the text of its `assertions` and the free-text
`description`, and
without the synthetic `script_code`, its parameters and secrets, a header's
value or a body.

A bulk action is judged whole before anything runs or is enqueued: an id no
check has is refused (422), and so is a selection that names a synthetic
check from a caller who is not `actor_is_admin` (403). Delete and modify
cascade or move, so they run as maintenance jobs, which judge their owner
again when they run.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_placement import Placement
from app.core.exceptions import CheckNotFoundException, ValidationException
from app.core.synthetic_guard import SYNTHETIC, require_admin_actor
from app.core.target_origin import reads_full_target, target_origin
from app.core.telemetry import spanned
from app.crud.check_crud import CheckCRUD
from app.models.check_model import Check
from app.models.enum_model import (
    CheckHealthStatus,
    CheckType,
    MaintenanceJobKind,
    UserRole,
)
from app.schemas.admin_check_schema import (
    BULK_MAX,
    AdminBulkChecks,
    AdminBulkModify,
    AdminCheckClone,
    AdminCheckCreate,
    AdminCheckDependents,
    AdminCheckFilters,
    AdminCheckUpdate,
    BulkCheckResult,
    CheckCounts,
    CheckPage,
    DependentsChange,
    TagCount,
)
from app.schemas.check_schema import CheckResponse
from app.schemas.check_tag_edit_schema import TagEdit
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.schemas.pagination_schema import build_pagination
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.shared.credential_mask import mask_credentials, mask_mapping
from app.shared.secret_mask import MASK

# A check with its current result's success and latency: None, None with none.
type CheckWithCurrent = tuple[Check, bool | None, float | None, float | None]


def _masked_assertions(
    assertions: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """What a check asserts, with every credential in it masked."""
    return None if assertions is None else [mask_mapping(each) for each in assertions]


class AdminCheckCoreService:
    """List, read, create, change, clone and delete checks for the admin API."""

    @staticmethod
    def _response(check: Check, role: UserRole) -> CheckResponse:
        response = CheckApiCoreService.to_response(
            check, check.agent.agent_name or str(check.agent_id)
        )
        if role == UserRole.VIEWER:
            return response.model_copy(
                update={
                    "target": target_origin(response.target),
                    "connection_string": target_origin(response.connection_string),
                    # A DNS-over-HTTPS nameserver is a URL and can carry a token.
                    "nameserver": target_origin(response.nameserver),
                    "query": mask_credentials(response.query),
                    "description": mask_credentials(response.description),
                    "assertions": _masked_assertions(response.assertions),
                    # Whatever a header or body holds, a viewer is told its name.
                    "headers": dict.fromkeys(response.headers or {}, MASK) or None,
                    "body": MASK if response.body else None,
                    "script_code": None,
                    "script_params": None,
                    "script_secrets": None,
                }
            )
        return response

    @staticmethod
    @spanned()
    async def _responses(
        db: AsyncSession, rows: Sequence[CheckWithCurrent], role: UserRole
    ) -> list[CheckResponse]:
        """Each check as served with its health as the status dashboard reads
        it: `rows` carry its current result's success, latency and the latency that
        degrades it (all None when it has none); the 24 h rates take one query, however many checks."""
        day = await CheckResultCoreService.get_24h_stats_batch(
            db, [check.id for check, _, _, _ in rows]
        )
        responses = []
        for check, success, latency_ms, slow_ms in rows:
            stats = day.get(check.id)
            if success is None:
                health = CheckHealthStatus.UNKNOWN
            elif success:
                health = CheckHealthStatus.UP
            else:
                health = CheckHealthStatus.DOWN
            responses.append(
                AdminCheckCoreService._response(check, role).model_copy(
                    update={
                        "latest_status": health,
                        "latest_latency_ms": latency_ms,
                        "degraded": slow_ms is not None,
                        "slowest_latency_ms": slow_ms,
                        "success_rate_24h": (
                            stats.successful / stats.total * 100
                            if stats and stats.total
                            else None
                        ),
                    }
                )
            )
        return responses

    @staticmethod
    @spanned()
    async def _with_current(
        db: AsyncSession, checks: Sequence[Check]
    ) -> list[CheckWithCurrent]:
        """`checks`, each with its current result (`_responses`): one query."""
        current = await CheckResultCoreService.get_current_results_batch(
            db, [check.id for check in checks]
        )
        rows: list[CheckWithCurrent] = []
        for check in checks:
            result = current.get(check.id)
            if result is None:
                rows.append((check, None, None, None))
            else:
                rows.append((check, result.success, result.latency_ms, result.slow_ms))
        return rows

    @staticmethod
    @spanned()
    async def _served(
        db: AsyncSession, checks: Sequence[Check], role: UserRole
    ) -> list[CheckResponse]:
        """`checks` as served, each with its health."""
        return await AdminCheckCoreService._responses(
            db, await AdminCheckCoreService._with_current(db, checks), role
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _an_agents_check(
        db: AsyncSession, check_id: UUID, *, include_script_code: bool = False
    ) -> Check:
        """The check, one an agent runs: a heartbeat has routes of its own, and v1's
        contract does not know its type.

        Raises:
            CheckNotFoundException: No such check, or a heartbeat.
        """
        check = await CheckCoreService.get_check_by_id(
            db, check_id, include_script_code=include_script_code
        )
        if check.check_type == CheckType.HEARTBEAT:
            raise CheckNotFoundException("checks", str(check_id))
        return check

    @staticmethod
    @spanned(ids=("check_id",))
    async def _reloaded(
        db: AsyncSession, check_id: UUID, role: UserRole
    ) -> CheckResponse:
        check = await AdminCheckCoreService._an_agents_check(
            db, check_id, include_script_code=True
        )
        (response,) = await AdminCheckCoreService._served(db, [check], role)
        return response

    @staticmethod
    @spanned(ids=("agent_id",))
    async def list_checks(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        status: CheckHealthStatus | None = None,
    ) -> CheckPage:
        """One page of checks, filtered, each with its health.

        The statement that filters on `status` also reads the health each check
        is served with, so a check cannot be listed under one status and served
        with another.
        """
        page = max(1, page)
        rows, total = await CheckCoreService.list_checks_with_health(
            db,
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=reads_full_target(role),
            status=status,
            limit=per_page,
            offset=(page - 1) * per_page,
        )
        pagination = build_pagination(page=page, per_page=per_page, total=total)
        return CheckPage.of(
            await AdminCheckCoreService._responses(db, rows, role),
            pagination,
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def count_checks(
        db: AsyncSession,
        role: UserRole,
        *,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        enabled_only: bool = False,
        tag: str | None = None,
        search: str | None = None,
        status: CheckHealthStatus | None = None,
    ) -> CheckCounts:
        """How many checks `list_checks` finds with these filters, and their tags.
        A viewer's search matches only what a viewer is shown, as there."""
        total, tags = await CheckCRUD.count_with_tags(
            db,
            placement=(
                await AgentAssignmentCoreService.placement(db)
                if status
                else Placement()
            ),
            agent_id=agent_id,
            check_type=check_type,
            enabled_only=enabled_only,
            tag=tag,
            search=search,
            search_full_target=reads_full_target(role),
            status=status,
        )
        return CheckCounts(
            total=total,
            tags=[TagCount(tag=name, count=count) for name, count in tags],
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_check(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> CheckResponse:
        return await AdminCheckCoreService._reloaded(db, check_id, role)

    @staticmethod
    @spanned()
    async def create_check(
        db: AsyncSession,
        role: UserRole,
        data: AdminCheckCreate,
        *,
        actor_is_admin: bool,
    ) -> CheckResponse:
        check = await CheckCoreService.create_check(
            db,
            data.agent_id,
            data.to_check_create(),
            actor_is_admin=actor_is_admin,
        )
        return await AdminCheckCoreService._reloaded(db, check.id, role)

    @staticmethod
    @spanned(ids=("check_id",))
    async def update_check(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        data: AdminCheckUpdate,
        *,
        actor_is_admin: bool,
    ) -> CheckResponse:
        await AdminCheckCoreService._an_agents_check(db, check_id)
        await CheckCoreService.update_check(
            db,
            check_id,
            data.settings(),
            actor_is_admin=actor_is_admin,
            tag_edit=TagEdit(tuple(data.add_tags or ()), tuple(data.remove_tags or ())),
        )
        return await AdminCheckCoreService._reloaded(db, check_id, role)

    @staticmethod
    @spanned(ids=("check_id",))
    async def set_enabled(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        *,
        enabled: bool,
        actor_is_admin: bool,
    ) -> CheckResponse:
        return await AdminCheckCoreService.update_check(
            db,
            role,
            check_id,
            AdminCheckUpdate(enabled=enabled),
            actor_is_admin=actor_is_admin,
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def clone_check(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        data: AdminCheckClone,
        *,
        actor_is_admin: bool,
        may_assign_alerts: bool,
    ) -> CheckResponse:
        """Copy a check, its alert assignments included.

        Raises:
            TokenScopeException: There are some to copy, and the token may not
                assign alerts; nothing is made.
        """
        source = await AdminCheckCoreService._an_agents_check(db, check_id)
        clone = await CheckCoreService.clone_check(
            db,
            check_id,
            data.agent_id or source.agent_id,
            data.overrides(),
            actor_is_admin=actor_is_admin,
            may_assign_alerts=may_assign_alerts,
        )
        return await AdminCheckCoreService._reloaded(db, clone.id, role)

    @staticmethod
    @spanned(ids=("check_id",))
    async def delete_check(
        db: AsyncSession, check_id: UUID, *, actor_is_admin: bool
    ) -> None:
        await AdminCheckCoreService._an_agents_check(db, check_id)
        await CheckCoreService.delete_check(db, check_id, actor_is_admin=actor_is_admin)

    # ── Bulk ────────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def _matching_ids(
        db: AsyncSession, filters: AdminCheckFilters, expected: int
    ) -> list[UUID]:
        """Every check `filters` list, an editor's search reading whole targets.

        Raises:
            ValidationException: Not `expected` checks match
        """
        found = await CheckCRUD.matching_ids(
            db,
            limit=BULK_MAX + 1,
            placement=(
                await AgentAssignmentCoreService.placement(db)
                if filters.status
                else Placement()
            ),
            agent_id=filters.agent_id,
            check_type=filters.check_type,
            enabled_only=filters.enabled_only,
            tag=filters.tag,
            search=filters.search,
            search_full_target=True,
            status=filters.status,
        )
        if len(found) != expected:
            matched = (
                f"more than {BULK_MAX:,}"
                if len(found) > BULK_MAX
                else f"{len(found):,}"
            )
            raise ValidationException(
                f"The filters match {matched} check(s) and expected_count is "
                f"{expected:,}, so nothing was done. List them with the same filters, "
                "then send the count you mean"
            )
        return found

    @staticmethod
    @spanned()
    async def judged_selection(
        db: AsyncSession, data: AdminBulkChecks, *, actor_is_admin: bool
    ) -> list[UUID]:
        """The checks `data` selects, the whole selection refused when any of it may
        not be acted on."""
        check_ids = (
            data.ids
            if data.filters is None
            else await AdminCheckCoreService._matching_ids(
                db, data.filters, data.expected_count or 0
            )
        )
        checks = await CheckCoreService.get_checks_by_ids(db, check_ids)
        found = {check.id for check in checks}
        missing = [check_id for check_id in check_ids if check_id not in found]
        if missing:
            more = f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""
            raise ValidationException(f"No check has the id {missing[0]}{more}")
        if any(check.check_type == SYNTHETIC for check in checks):
            require_admin_actor(actor_is_admin=actor_is_admin)
        return check_ids

    @staticmethod
    @spanned()
    async def bulk_set_enabled(
        db: AsyncSession,
        data: AdminBulkChecks,
        *,
        enabled: bool,
        actor_is_admin: bool,
    ) -> BulkCheckResult:
        """Enable or disable the checks now: an in-place change, safe in a request."""
        ids = await AdminCheckCoreService.judged_selection(
            db, data, actor_is_admin=actor_is_admin
        )
        result = await CheckCoreService.bulk_set_enabled(
            db, ids, enabled=enabled, actor_is_admin=actor_is_admin
        )
        return BulkCheckResult(
            success_count=result["success_count"],
            failure_count=result["failure_count"],
            errors=result["errors"],
        )

    @staticmethod
    @spanned()
    async def judge_bulk_delete(
        db: AsyncSession, data: AdminBulkChecks, *, actor_is_admin: bool
    ) -> list[UUID]:
        """The checks a bulk delete is for, once all of them may be deleted.

        Raises:
            ValidationException: They are chosen by their health, which changes by
                itself: as many can match and not be the ones that were listed
        """
        if data.filters is not None and data.filters.status is not None:
            raise ValidationException(
                "A delete takes no status filter, since a check's health changes by "
                "itself. List them with it, then delete them by check_ids"
            )
        return await AdminCheckCoreService.judged_selection(
            db, data, actor_is_admin=actor_is_admin
        )

    @staticmethod
    @spanned()
    async def enqueue_bulk_delete(
        db: AsyncSession,
        owner_id: UUID,
        data: AdminBulkChecks,
        *,
        actor_is_admin: bool,
    ) -> MaintenanceJobResponse:
        """Delete the checks and their results in the maintenance worker."""
        ids = await AdminCheckCoreService.judge_bulk_delete(
            db, data, actor_is_admin=actor_is_admin
        )
        return await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.BULK_CHECK_DELETE,
            target_id=None,
            params={"check_ids": [str(check_id) for check_id in ids]},
            owner_id=owner_id,
            actor_is_admin=actor_is_admin,
        )

    @staticmethod
    @spanned()
    async def judge_bulk_modify(
        db: AsyncSession, data: AdminBulkModify, *, actor_is_admin: bool
    ) -> dict[str, Any]:
        """What the job of a bulk modify is given, once the request may be queued."""
        ids = await AdminCheckCoreService.judged_selection(
            db, data, actor_is_admin=actor_is_admin
        )
        if data.sets_script:
            await AdminCheckCoreService._require_scripts(db, ids, data.script_ref)
        if data.agent_id is not None:
            await CheckCoreService.get_admitted_agent(db, data.agent_id)
        if data.alert_id is not None:
            await AlertCoreService.get_alert_by_id(db, data.alert_id)
        return {
            "check_ids": [str(check_id) for check_id in ids],
            "update_fields": data.update_fields().model_dump(exclude_unset=True),
            "new_agent_id": str(data.agent_id) if data.agent_id else None,
            "alert_id": str(data.alert_id) if data.alert_id else None,
            "add_tags": data.add_tags or [],
            "remove_tags": data.remove_tags or [],
        }

    @staticmethod
    @spanned()
    async def enqueue_bulk_modify(
        db: AsyncSession,
        owner_id: UUID,
        data: AdminBulkModify,
        *,
        actor_is_admin: bool,
    ) -> MaintenanceJobResponse:
        """Change, move or alert the checks in the maintenance worker."""
        return await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.BULK_CHECK_MODIFY,
            target_id=None,
            params=await AdminCheckCoreService.judge_bulk_modify(
                db, data, actor_is_admin=actor_is_admin
            ),
            owner_id=owner_id,
            actor_is_admin=actor_is_admin,
        )

    @staticmethod
    @spanned()
    async def _require_scripts(
        db: AsyncSession, check_ids: list[UUID], script_ref: str | None
    ) -> None:
        """Refuse a script for checks that run none, or one there is not.

        Raises:
            ValidationException: It says which.
        """
        others = [
            check
            for check in await CheckCoreService.get_checks_by_ids(db, check_ids)
            if check.check_type != SYNTHETIC
        ]
        if others:
            raise ValidationException(
                f"{len(others)} of the checks are not synthetic, and run no script "
                f"(the first is {others[0].display_name})"
            )
        if script_ref and script_ref not in await SharedScriptCoreService.names(db):
            raise ValidationException(f"There is no shared script named {script_ref}")

    # ── Dependents ──────────────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_dependents(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> list[CheckResponse]:
        """The checks an agent runs that depend on `check_id`; a heartbeat says so
        itself."""
        await CheckCoreService.get_check_by_id(db, check_id)
        dependents = await CheckDependencyCoreService.list_dependents(db, check_id)
        return await AdminCheckCoreService._served(
            db, [c for c in dependents if c.check_type != CheckType.HEARTBEAT], role
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def set_dependents(
        db: AsyncSession,
        check_id: UUID,
        data: AdminCheckDependents,
        *,
        actor_is_admin: bool,
    ) -> DependentsChange:
        """Make `data.dependent_ids` exactly the checks that depend on `check_id`,
        its heartbeats apart."""
        await CheckCoreService.get_check_by_id(db, check_id)
        added, removed = await CheckDependencyCoreService.set_dependents(
            db,
            check_id,
            list(dict.fromkeys(data.dependent_ids)),
            actor_is_admin=actor_is_admin,
        )
        return DependentsChange(added=added, removed=removed)
