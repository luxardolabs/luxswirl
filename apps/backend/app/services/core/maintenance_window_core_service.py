"""
Maintenance window core service - the windows as the admin API, MCP and the web serve
them, and what the pages say of one that is open.

What a window covers is `MaintenanceCoverCoreService`'s to say, and what happens to a
notification it holds `MaintenanceHoldCoreService`'s.
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    MaintenanceWindowNotFoundException,
    MaintenanceWindowNotOpenException,
    StaleMaintenanceWindowException,
    ValidationException,
    value_error_message,
)
from app.core.telemetry import spanned
from app.crud.maintenance_window_crud import MaintenanceWindowCRUD
from app.models.enum_model import (
    MaintenanceWindowKind,
    MaintenanceWindowState,
    Weekday,
)
from app.models.maintenance_window_model import MaintenanceWindow
from app.schemas.maintenance_window_schema import (
    SCHEDULE_FIELDS,
    CheckMaintenance,
    CoveredNow,
    MaintenanceWindowCreate,
    MaintenanceWindowPage,
    MaintenanceWindowResponse,
    MaintenanceWindowUpdate,
    PublicMaintenance,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
    schedule_of,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.maintenance_window")

# The most windows that are not over: each is read for every decision.
MAX_LIVE_WINDOWS = 200
# How long before it opens a status page says that a window is planned.
ANNOUNCED = timedelta(days=7)


class MaintenanceWindowCoreService:
    """List, read, make, change, end and delete maintenance windows."""

    # ── Reads ────────────────────────────────────────────────────────────────

    @staticmethod
    def _standing(
        window: MaintenanceWindow, now: datetime
    ) -> tuple[MaintenanceWindowState, datetime | None, datetime | None]:
        """Where a window stands, and its present or next opening."""
        schedule = schedule_of(window)
        opening = schedule.open_at(now)
        if opening is not None:
            return MaintenanceWindowState.OPEN, opening.opens_at, opening.closes_at
        opening = schedule.next_after(now)
        if opening is not None:
            return MaintenanceWindowState.UPCOMING, opening.opens_at, opening.closes_at
        return MaintenanceWindowState.OVER, None, None

    @staticmethod
    @spanned()
    async def _served(
        db: AsyncSession, windows: Sequence[MaintenanceWindow], now: datetime
    ) -> list[MaintenanceWindowResponse]:
        rows = await MaintenanceCoverCoreService.window_rows(db, windows)
        reach, enabled = await MaintenanceCoverCoreService.reach(db, rows)
        served = []
        for window, row in zip(windows, rows, strict=True):
            state, opens_at, closes_at = MaintenanceWindowCoreService._standing(
                window, now
            )
            covered = reach[window.id]
            served.append(
                MaintenanceWindowResponse(
                    id=window.id,
                    name=window.name,
                    kind=window.kind,
                    state=state,
                    opens_at=opens_at,
                    closes_at=closes_at,
                    starts_at=window.starts_at,
                    ends_at=window.ends_at,
                    days=[Weekday(day) for day in window.days],
                    start_time=window.start_time,
                    duration_minutes=window.duration_minutes,
                    time_zone=window.time_zone,
                    tags=list(window.tags),
                    agent_ids=sorted(row.agent_ids),
                    check_ids=sorted(row.check_ids),
                    include_dependents=window.include_dependents,
                    covers_now=CoveredNow(
                        checks=len(covered.checks & enabled),
                        checks_in_part=len(covered.in_part & enabled),
                        agents=len(covered.agents),
                    ),
                    show_on_status_pages=window.show_on_status_pages,
                    public_text=window.public_text,
                    created_by=window.created_by,
                    created_at=window.created_at,
                    updated_at=window.updated_at,
                )
            )
        return served

    @staticmethod
    @spanned()
    async def list_windows(
        db: AsyncSession,
        *,
        page: int,
        per_page: int,
        state: MaintenanceWindowState | None = None,
    ) -> MaintenanceWindowPage:
        """One page of windows: those open, by when they close; those to come, by when
        they open; and those over, the last to end first."""
        now, page = utc_now(), max(1, page)
        standing = {
            window: MaintenanceWindowCoreService._standing(window, now)
            for window in await MaintenanceWindowCRUD.list_live(db, now)
        }
        order = list(MaintenanceWindowState)

        def turn(window: MaintenanceWindow) -> tuple[int, datetime]:
            where, opens_at, closes_at = standing[window]
            at = closes_at if where == MaintenanceWindowState.OPEN else opens_at
            return order.index(where), at or now

        live = sorted(
            (
                window
                for window, (where, _, _) in standing.items()
                if state in (None, where)
            ),
            key=turn,
        )
        skip = (page - 1) * per_page
        shown = live[skip : skip + per_page]
        total = len(live)
        if state in (None, MaintenanceWindowState.OVER):
            over, over_total = await MaintenanceWindowCRUD.list_over(
                db,
                now,
                skip=max(0, skip - total),
                limit=per_page - len(shown),
            )
            shown += over
            total += over_total
        return MaintenanceWindowPage.of(
            await MaintenanceWindowCoreService._served(db, shown, now),
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    @spanned(ids=("window_id",))
    async def get_window(
        db: AsyncSession, window_id: UUID
    ) -> MaintenanceWindowResponse:
        window = await MaintenanceWindowCRUD.get(db, window_id)
        if window is None:
            raise MaintenanceWindowNotFoundException(window_id)
        return (await MaintenanceWindowCoreService._served(db, [window], utc_now()))[0]

    # ── Writes ───────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def still_there(
        db: AsyncSession, check_ids: Collection[UUID], agent_ids: Collection[UUID]
    ) -> tuple[list[UUID], list[UUID]]:
        """Those of these checks and agents that exist: a form may have been opened
        before one was deleted."""
        found = {
            check.id
            for check in await CheckCoreService.get_checks_by_ids(db, list(check_ids))
        }
        agents = await MaintenanceWindowCRUD.agent_tags(db, agent_ids)
        return (
            [check_id for check_id in check_ids if check_id in found],
            [agent_id for agent_id in agent_ids if agent_id in agents],
        )

    @staticmethod
    @spanned()
    async def _require_named(
        db: AsyncSession, check_ids: Collection[UUID], agent_ids: Collection[UUID]
    ) -> None:
        """Every check and agent named exists."""
        checks, agents = await MaintenanceWindowCoreService.still_there(
            db, check_ids, agent_ids
        )
        missing = [check_id for check_id in check_ids if check_id not in checks]
        if missing:
            raise ValidationException(f"No check has the id {missing[0]}")
        unknown = [agent_id for agent_id in agent_ids if agent_id not in agents]
        if unknown:
            raise ValidationException(f"No agent has the id {unknown[0]}")

    @staticmethod
    @spanned()
    async def _require_room(db: AsyncSession, now: datetime) -> None:
        """One more window that is not over fits, held until the transaction ends."""
        await MaintenanceWindowCRUD.hold_limit(db)
        if await MaintenanceWindowCRUD.count_live(db, now) >= MAX_LIVE_WINDOWS:
            raise ValidationException(
                f"There are already {MAX_LIVE_WINDOWS} maintenance windows that are not "
                "over: delete one first"
            )

    @staticmethod
    def _write(
        window: MaintenanceWindow, data: MaintenanceWindowCreate, now: datetime
    ) -> None:
        """Give a window what `data` says, its schedule judged whole."""
        weekly = data.kind == MaintenanceWindowKind.WEEKLY
        try:
            data.require_whole()
            starts_at, ends_at = (None, None) if weekly else data.once(now)
        except ValueError as e:
            raise ValidationException(value_error_message(e)) from None
        window.name = data.name
        window.kind = data.kind
        window.starts_at = starts_at
        window.ends_at = ends_at
        window.days = [day.value for day in data.days or ()]
        window.start_time = data.start_time
        window.duration_minutes = data.duration_minutes if weekly else None
        window.time_zone = data.time_zone
        window.tags = list(data.tags)
        window.include_dependents = data.include_dependents
        window.show_on_status_pages = data.show_on_status_pages
        window.public_text = data.public_text

    @staticmethod
    @spanned()
    async def create_window(
        db: AsyncSession, data: MaintenanceWindowCreate, username: str
    ) -> MaintenanceWindowResponse:
        now = utc_now()
        window = MaintenanceWindow(id=uuid4(), created_by=username)
        MaintenanceWindowCoreService._write(window, data, now)
        if window.ends_at is not None and window.ends_at <= now:
            raise ValidationException("ends_at is in the past")
        await MaintenanceWindowCoreService._require_named(
            db, data.check_ids, data.agent_ids
        )
        await MaintenanceWindowCoreService._require_room(db, now)
        await MaintenanceWindowCRUD.save(db, window)
        await MaintenanceWindowCRUD.name_checks(db, window.id, data.check_ids)
        await MaintenanceWindowCRUD.name_agents(db, window.id, data.agent_ids)
        logger.info(
            "Maintenance window created",
            extra={"window_id": str(window.id), "username": username},
        )
        return await MaintenanceWindowCoreService.get_window(db, window.id)

    @staticmethod
    @spanned(ids=("window_id",))
    async def _locked(db: AsyncSession, window_id: UUID) -> MaintenanceWindow:
        window = await MaintenanceWindowCRUD.lock(db, window_id)
        if window is None:
            raise MaintenanceWindowNotFoundException(window_id)
        return window

    @staticmethod
    @spanned()
    async def _stored(db: AsyncSession, window: MaintenanceWindow) -> dict[str, Any]:
        """A window as the body that would make it."""
        checks = await MaintenanceWindowCRUD.named_checks(db, [window.id])
        agents = await MaintenanceWindowCRUD.named_agents(db, [window.id])
        return {
            "name": window.name,
            "kind": window.kind,
            "starts_at": window.starts_at,
            "ends_at": window.ends_at,
            "days": list(window.days) or None,
            "start_time": window.start_time,
            "duration_minutes": window.duration_minutes,
            "time_zone": window.time_zone,
            "tags": list(window.tags),
            "agent_ids": sorted(agents.get(window.id, ())),
            "check_ids": sorted(checks.get(window.id, ())),
            "include_dependents": window.include_dependents,
            "show_on_status_pages": window.show_on_status_pages,
            "public_text": window.public_text,
        }

    @staticmethod
    def _changed(
        stored: dict[str, Any], changes: MaintenanceWindowUpdate
    ) -> MaintenanceWindowCreate:
        """The window as `changes` leave it, held to what a new one is."""
        sent = changes.model_dump(exclude_unset=True)
        whole = {**stored, **sent}
        if whole["kind"] != stored["kind"]:
            # Nothing of the schedule it had says anything of the one it is given.
            whole |= {
                name: sent.get(name)
                for name in SCHEDULE_FIELDS
                if name not in ("kind", "time_zone")
            }
        elif sent.get("duration_minutes") and "ends_at" not in sent:
            whole["ends_at"] = None
        try:
            return MaintenanceWindowCreate(**whole)
        except ValueError as e:
            raise ValidationException(value_error_message(e)) from None

    @staticmethod
    @spanned(ids=("window_id",))
    async def update_window(
        db: AsyncSession,
        window_id: UUID,
        changes: MaintenanceWindowUpdate,
        username: str,
        *,
        drawn: datetime | None = None,
    ) -> MaintenanceWindowResponse:
        """Change the fields sent. What the window no longer covers, or no longer
        holds back as it closes sooner, is told of as after any window.

        Raises:
            StaleMaintenanceWindowException: It is not as it was at `drawn`, when the
                form that is saved was opened.
        """
        now = utc_now()
        window = await MaintenanceWindowCoreService._locked(db, window_id)
        if drawn is not None and window.updated_at != drawn:
            raise StaleMaintenanceWindowException
        stored = await MaintenanceWindowCoreService._stored(db, window)
        data = MaintenanceWindowCoreService._changed(stored, changes)
        was_over = window.ends_at is not None and window.ends_at <= now
        before = schedule_of(window)
        MaintenanceWindowCoreService._write(window, data, now)
        rescheduled = schedule_of(window) != before
        window.ended_at = schedule_of(window).ended_like(before)
        if rescheduled:
            if window.ends_at is not None and window.ends_at <= now:
                raise ValidationException(
                    "ends_at is in the past: to close the window, end it"
                )
            if was_over:
                await MaintenanceWindowCoreService._require_room(db, now)
        await MaintenanceWindowCoreService._require_named(
            db,
            set(data.check_ids) - set(stored["check_ids"]),
            set(data.agent_ids) - set(stored["agent_ids"]),
        )
        window.updated_at = now
        await MaintenanceWindowCRUD.save(db, window)
        await MaintenanceWindowCRUD.name_checks(db, window.id, data.check_ids)
        await MaintenanceWindowCRUD.name_agents(db, window.id, data.agent_ids)
        logger.info(
            "Maintenance window changed",
            extra={"window_id": str(window.id), "username": username},
        )
        return await MaintenanceWindowCoreService.get_window(db, window.id)

    @staticmethod
    @spanned(ids=("window_id",))
    async def end_window(
        db: AsyncSession, window_id: UUID, username: str
    ) -> MaintenanceWindowResponse:
        """Close an open window now. A weekly one opens again on its next day.

        Raises:
            MaintenanceWindowNotOpenException: It is not open.
        """
        now = utc_now()
        window = await MaintenanceWindowCoreService._locked(db, window_id)
        if schedule_of(window).open_at(now) is None:
            raise MaintenanceWindowNotOpenException
        if window.is_weekly:
            window.ended_at = now
        else:
            window.ends_at = now
        window.updated_at = now
        await MaintenanceWindowCRUD.save(db, window)
        logger.info(
            "Maintenance window ended",
            extra={"window_id": str(window.id), "username": username},
        )
        return await MaintenanceWindowCoreService.get_window(db, window.id)

    @staticmethod
    @spanned(ids=("window_id",))
    async def delete_window(db: AsyncSession, window_id: UUID, username: str) -> None:
        """Delete a window: what an open one held is told of, if it still goes on."""
        window = await MaintenanceWindowCoreService._locked(db, window_id)
        await MaintenanceWindowCRUD.delete(db, window)
        logger.info(
            "Maintenance window deleted",
            extra={"window_id": str(window_id), "username": username},
        )

    # ── What the pages say ───────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def of_checks(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, CheckMaintenance]:
        """The window that covers each of these checks now, if one does."""
        if not check_ids:
            return {}
        now = utc_now()
        cover = await MaintenanceCoverCoreService.cover(db, [now], check_ids)
        found: dict[UUID, CheckMaintenance] = {}
        for check_id in check_ids if cover else ():
            held = cover.holds_check(check_id, now)
            in_part = held is None
            for agent_id in cover.away(check_id, now) if in_part else ():
                held = cover.holds_agent(agent_id, now)
            if held is not None:
                found[check_id] = CheckMaintenance(
                    name=held.name, until=held.until, in_part=in_part
                )
        return found

    @staticmethod
    @spanned()
    async def shown_version(db: AsyncSession) -> tuple[int, datetime | None]:
        """What changes with any window marked for the status pages: a page's kept
        render is of one version."""
        return await MaintenanceWindowCRUD.marked_version(db)

    @staticmethod
    @spanned()
    async def announced(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> list[PublicMaintenance]:
        """What a status page that shows these checks says of planned work: of each
        window marked for it that covers one of them, open or soon to be, its public
        text and its times, and nothing else."""
        now = utc_now()
        marked = [
            window
            for window in await MaintenanceWindowCRUD.list_between(
                db, now, now + ANNOUNCED
            )
            if window.show_on_status_pages and window.public_text
        ]
        shown = set(check_ids)
        if not marked or not shown:
            return []
        reach, _ = await MaintenanceCoverCoreService.reach(
            db, await MaintenanceCoverCoreService.window_rows(db, marked)
        )
        found = []
        for window in marked:
            state, opens_at, closes_at = MaintenanceWindowCoreService._standing(
                window, now
            )
            covered = reach[window.id]
            if (
                opens_at is None
                or closes_at is None
                or opens_at > now + ANNOUNCED
                or shown.isdisjoint(covered.checks | covered.in_part)
            ):
                continue
            found.append(
                PublicMaintenance(
                    text=window.public_text or "",
                    opens_at=opens_at,
                    closes_at=closes_at,
                    is_open=state == MaintenanceWindowState.OPEN,
                )
            )
        return sorted(found, key=lambda each: each.opens_at)
