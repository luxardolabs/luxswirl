"""
Admin heartbeat core service - heartbeats as the admin API, MCP and the web serve them.

The address a job calls is a credential, and what it says as it fails can hold one,
so a viewer is shown neither.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckNotFoundException
from app.core.route_urls import route_path
from app.core.telemetry import spanned
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.check_model import Check
from app.models.enum_model import (
    CheckHealthStatus,
    CheckType,
    HeartbeatCallKind,
    UserRole,
)
from app.schemas.heartbeat_activity_schema import (
    HeartbeatCallDetail,
    HeartbeatCallPage,
    HeartbeatRunPage,
)
from app.schemas.heartbeat_schema import (
    HeartbeatCreate,
    HeartbeatPage,
    HeartbeatResponse,
    HeartbeatSchedule,
    HeartbeatSchedulePreview,
    HeartbeatScheduleResponse,
    HeartbeatUpdate,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core._heartbeat_due import next_times, require_schedule
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.heartbeat_activity_core_service import (
    HeartbeatActivityCoreService,
)
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.shared.credential_mask import mask_credentials


class AdminHeartbeatCoreService:
    """List, read, make, change and delete heartbeats."""

    @staticmethod
    @spanned()
    async def _served(
        db: AsyncSession,
        rows: Sequence[tuple[Check, bool | None]],
        role: UserRole,
    ) -> list[HeartbeatResponse]:
        """Each check, with its current result's success, as `role` reads it."""
        ids = [check.id for check, _ in rows]
        beats = await HeartbeatCRUD.get_many(db, ids)
        day = await CheckResultCoreService.get_24h_stats_batch(db, ids)
        viewer = role == UserRole.VIEWER
        said = {} if viewer else await HeartbeatCRUD.last_outputs(db, ids)
        going_on = await HeartbeatActivityCRUD.newest_going_on(db, ids)
        now = utc_now()

        def rules(keywords: list[str] | None) -> list[str]:
            return [
                (mask_credentials(word) or "") if viewer else word
                for word in keywords or []
            ]

        served = []
        for check, success in rows:
            beat = beats.get(check.id)
            if beat is None:
                continue
            stats = day.get(check.id)
            run = going_on.get(check.id)
            running_since = run.started_at if run else None
            served.append(
                HeartbeatResponse(
                    id=check.id,
                    display_name=check.display_name,
                    description=(
                        mask_credentials(check.description)
                        if viewer
                        else check.description
                    ),
                    period_seconds=HeartbeatCoreService.period(check),
                    schedule=(
                        HeartbeatScheduleResponse.model_validate(beat.schedule)
                        if beat.schedule
                        else None
                    ),
                    next_times=next_times(beat, now),
                    grace_seconds=beat.grace_seconds,
                    tags=check.tags or [],
                    enabled=check.enabled,
                    depends_on_check_id=check.depends_on_check_id,
                    ping_path=None
                    if viewer
                    else route_path("api.ping.store", token=beat.token),
                    last_call_at=beat.last_call_at,
                    last_output=said.get(check.id),
                    due_at=beat.due_at,
                    latest_status=(
                        CheckHealthStatus.UNKNOWN
                        if success is None
                        else CheckHealthStatus.UP
                        if success
                        else CheckHealthStatus.DOWN
                    ),
                    late=(
                        check.enabled
                        and success is True
                        and beat.is_late(now, running_since)
                    ),
                    max_run_seconds=beat.max_run_seconds,
                    tell_unusual_runs=beat.tell_unusual_runs,
                    must_contain=rules(beat.must_contain),
                    must_not_contain=rules(beat.must_not_contain),
                    running_since=running_since,
                    last_run_seconds=beat.last_run_seconds,
                    success_rate_24h=(
                        stats.successful / stats.total * 100
                        if stats and stats.total
                        else None
                    ),
                    created_at=check.created_at,
                    updated_at=check.updated_at,
                )
            )
        return served

    @staticmethod
    @spanned()
    async def list_heartbeats(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        tag: str | None = None,
        search: str | None = None,
        status: CheckHealthStatus | None = None,
        enabled_only: bool = False,
    ) -> HeartbeatPage:
        """One page of heartbeats by name."""
        page = max(1, page)
        rows, total = await CheckCoreService.list_checks_with_health(
            db,
            check_type=CheckType.HEARTBEAT,
            tag=tag,
            search=search,
            status=status,
            enabled_only=enabled_only,
            limit=per_page,
            offset=(page - 1) * per_page,
        )
        return HeartbeatPage.of(
            await AdminHeartbeatCoreService._served(
                db, [(check, success) for check, success, _, _ in rows], role
            ),
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_heartbeat(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> HeartbeatResponse:
        """
        Raises:
            CheckNotFoundException: No heartbeat has this id.
        """
        check = await CheckCoreService.get_check_by_id(db, check_id)
        current = await CheckResultCoreService.get_current_results_batch(db, [check_id])
        result = current.get(check_id)
        served = await AdminHeartbeatCoreService._served(
            db, [(check, result.success if result else None)], role
        )
        if not served:
            raise CheckNotFoundException("heartbeats", str(check_id))
        return served[0]

    @staticmethod
    @spanned(ids=("check_id",))
    async def export_heartbeat(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> HeartbeatCreate:
        """The settings of a heartbeat, as `create_heartbeat` takes them here or on
        another server, where it gets an address of its own.

        Raises:
            CheckNotFoundException: No heartbeat has this id.
        """
        beat = await AdminHeartbeatCoreService.get_heartbeat(db, role, check_id)
        settings = beat.model_dump(include=set(HeartbeatCreate.model_fields))
        # As stored: what a later release refuses to save is still handed out.
        if beat.schedule is not None:
            settings["period_seconds"] = None
            settings["schedule"] = HeartbeatSchedule.model_construct(
                **beat.schedule.model_dump()
            )
        return HeartbeatCreate.model_construct(**settings)

    @staticmethod
    def preview_schedule(schedule: HeartbeatSchedule) -> HeartbeatSchedulePreview:
        """When a schedule that is not saved comes next.

        Raises:
            ValidationException: It could not be saved (`require_schedule`).
        """
        now = utc_now()
        return HeartbeatSchedulePreview(
            next_times=require_schedule(schedule, now).times(now)
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_calls(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        *,
        page: int,
        per_page: int,
        kind: HeartbeatCallKind | None = None,
    ) -> HeartbeatCallPage:
        """One page of its calls (raises CheckNotFoundException)."""
        await AdminHeartbeatCoreService._require(db, check_id)
        return await HeartbeatActivityCoreService.list_calls(
            db, role, check_id, page=page, per_page=per_page, kind=kind
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_call(
        db: AsyncSession, role: UserRole, check_id: UUID, call_id: UUID
    ) -> HeartbeatCallDetail:
        """One of its calls, with its text for an editor (raises NotFoundException)."""
        await AdminHeartbeatCoreService._require(db, check_id)
        return await HeartbeatActivityCoreService.get_call(db, role, check_id, call_id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_runs(
        db: AsyncSession, check_id: UUID, *, page: int, per_page: int
    ) -> HeartbeatRunPage:
        """One page of its runs (raises CheckNotFoundException)."""
        await AdminHeartbeatCoreService._require(db, check_id)
        return await HeartbeatActivityCoreService.list_runs(
            db, check_id, page=page, per_page=per_page
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _require(db: AsyncSession, check_id: UUID) -> None:
        if await HeartbeatCRUD.get(db, check_id) is None:
            raise CheckNotFoundException("heartbeats", str(check_id))

    @staticmethod
    @spanned()
    async def create_heartbeat(
        db: AsyncSession, role: UserRole, data: HeartbeatCreate
    ) -> HeartbeatResponse:
        check, _ = await HeartbeatCoreService.create(db, data)
        return await AdminHeartbeatCoreService.get_heartbeat(db, role, check.id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def update_heartbeat(
        db: AsyncSession, role: UserRole, check_id: UUID, data: HeartbeatUpdate
    ) -> HeartbeatResponse:
        await HeartbeatCoreService.update(db, check_id, data)
        return await AdminHeartbeatCoreService.get_heartbeat(db, role, check_id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def replace_address(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> HeartbeatResponse:
        """Give the heartbeat a new address; the old one is refused from then on."""
        await HeartbeatCoreService.replace_token(db, check_id)
        return await AdminHeartbeatCoreService.get_heartbeat(db, role, check_id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def delete_heartbeat(db: AsyncSession, check_id: UUID) -> None:
        """Delete the heartbeat and its results."""
        await AdminHeartbeatCoreService.get_heartbeat(db, UserRole.VIEWER, check_id)
        await CheckCoreService.delete_check(db, check_id)
