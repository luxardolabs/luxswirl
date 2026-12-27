"""
Maintenance holds - what a window kept from being sent, and when that ends.

A notification decided while a window covers its subject is not written: a row would
make the outage look told. The hold recorded instead names the window, for the answers
that say what happened, and stays open until the subject is judged again: soon after no
window covers it any longer, whether the window closed, was changed, was ended early or
was deleted. A hold of something that ended inside the window ends with it.

One of an alert a silence pass judges (`no_data`, `agent_offline`) is ended by the
first pass that no longer holds it; every other by the alert decision worker
(`AlertDecisionCoreService.judge_released`).
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_coverage_crud import SILENCE_TRIGGERS
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.maintenance_window_crud import (
    MaintenanceHoldCRUD,
    MaintenanceWindowCRUD,
)
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.maintenance_window_model import MaintenanceHold
from app.models.notification_log_model import NotificationLog
from app.schemas.insight_schema import HeldNotice
from app.schemas.maintenance_cover_schema import (
    AgentPayload,
    Cover,
    HeldBy,
    HeldByWindow,
    maintenance_reason,
)
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.maintenance_hold")

# How long after a window closes what it held is judged: the results measured in it
# are in by then (an agent reports every 10 s), so an outage it saw the end of is not
# told. A result measured after the end is judged at once, as any.
SETTLE = timedelta(seconds=30)
# The most holds one answer is made from.
_MAX_HOLDS = 5_000


class MaintenanceHoldCoreService:
    """Records what windows held and finds what is due to be judged again."""

    @staticmethod
    async def note(
        db: AsyncSession,
        alert_id: UUID,
        held_by: HeldBy,
        since: datetime,
        *,
        check_id: UUID | None = None,
        agent_id: UUID | None = None,
    ) -> None:
        """Record that `held_by` held the alert's notification about a check, or
        about an agent; once for as long as it holds."""
        about = agent_id if check_id is None else held_by.agent_id
        for hold in await MaintenanceHoldCRUD.open_of_pair(
            db, alert_id, check_id, about
        ):
            if hold.window_id == held_by.window_id and hold.agent_id == about:
                return
        await MaintenanceHoldCRUD.add(
            db,
            MaintenanceHold(
                alert_id=alert_id,
                check_id=check_id,
                agent_id=about,
                window_id=held_by.window_id,
                window_name=held_by.name,
                since=since,
            ),
        )
        logger.info(
            "Notification held by a maintenance window",
            extra={
                "alert_id": str(alert_id),
                "check_id": str(check_id) if check_id else None,
                "agent_id": str(about) if about else None,
                "window_id": str(held_by.window_id),
            },
        )

    @staticmethod
    async def end_for(db: AsyncSession, alert_id: UUID, check_id: UUID) -> None:
        """End what is held of an alert about a check: it is over, and nobody is owed
        a word of it."""
        holds = await MaintenanceHoldCRUD.open_of_pair(db, alert_id, check_id, None)
        await MaintenanceHoldCRUD.release(db, [hold.id for hold in holds], utc_now())

    @staticmethod
    def released(
        holds: Sequence[MaintenanceHold], cover: Cover, now: datetime
    ) -> list[MaintenanceHold]:
        """Those of `holds`, each about a check, that no window has held since
        `SETTLE` before `now`. `cover` is of both moments."""
        return [
            hold
            for hold in holds
            if hold.check_id is not None
            and not any(
                cover.holds_check(hold.check_id, at)
                or (hold.agent_id and cover.holds_agent(hold.agent_id, at))
                for at in (now, now - SETTLE)
            )
        ]

    @staticmethod
    async def of_check(db: AsyncSession, check_id: UUID) -> Sequence[MaintenanceHold]:
        """What is still held about a check, of the alerts judged on its results."""
        return await MaintenanceHoldCRUD.open_holds(
            db, SILENCE_TRIGGERS, others=True, check_ids=[check_id]
        )

    @staticmethod
    async def of_silences(db: AsyncSession) -> Sequence[MaintenanceHold]:
        """What is still held of the alerts a silence pass judges."""
        return await MaintenanceHoldCRUD.open_holds(db, SILENCE_TRIGGERS)

    @staticmethod
    async def checks_released(db: AsyncSession, now: datetime) -> list[UUID]:
        """The checks with a notification that was held and no longer is."""
        holds = await MaintenanceHoldCRUD.open_holds(db, SILENCE_TRIGGERS, others=True)
        if not holds:
            return []
        cover = await MaintenanceCoverCoreService.cover(
            db,
            (now, now - SETTLE),
            {hold.check_id for hold in holds if hold.check_id},
            {hold.agent_id for hold in holds if hold.agent_id},
        )
        freed = MaintenanceHoldCoreService.released(holds, cover, now)
        return list(dict.fromkeys(hold.check_id for hold in freed if hold.check_id))

    @staticmethod
    def found_by(row: NotificationLog) -> UUID | None:
        """The agent whose result a queued notification tells of, as its payload
        names it; None when it does not, or not in a way this release reads."""
        try:
            return AgentPayload.model_validate(row.payload or {}).agent_id
        except ValidationError:
            return None

    @staticmethod
    async def holding_row(
        db: AsyncSession, row: NotificationLog, cover: Cover, now: datetime
    ) -> str | None:
        """The name of the window that holds a notification decided before, at its
        delivery; None when none does.

        One held once waits, too, until its check is judged again: whether what it
        tells of ended meanwhile is known then (`over`)."""
        by_result = row.alert.trigger_type not in SILENCE_TRIGGERS
        if row.check_id is None:
            held = cover.holds_agent(row.agent_id, now) if row.agent_id else None
        else:
            held = cover.holds_check(row.check_id, now)
            teller = MaintenanceHoldCoreService.found_by(row)
            if held is None and teller is not None:
                held = cover.holds_agent(teller, now)
            if held is not None and by_result:
                await MaintenanceHoldCoreService.note(
                    db,
                    row.alert_id,
                    held,
                    row.check_result_timestamp or row.sent_at,
                    check_id=row.check_id,
                )
        if held is not None:
            return held.name
        if row.held_by is not None and row.check_id is not None and by_result:
            waits = await MaintenanceHoldCRUD.open_of_pair(
                db, row.alert_id, row.check_id, None
            )
            return row.held_by if waits else None
        return None

    @staticmethod
    async def over(db: AsyncSession, row: NotificationLog) -> bool:
        """Whether what a held row tells of ended, or gave way to other news, before
        the row could be delivered. A recovery stays true."""
        if (row.payload or {}).get("is_recovery"):
            return False
        if row.alert.trigger_type not in SILENCE_TRIGGERS:
            return await NotificationLogCRUD.followed_by_other_news(db, row)
        if row.check_id is not None:
            newest = await CheckResultCRUD.newest_result_after(
                db, row.check_id, row.sent_at
            )
            return newest is not None
        agent = (
            await AgentCRUD.get_by_id_with_checks(db, row.agent_id)
            if row.agent_id is not None
            else None
        )
        return agent is None or (
            agent.last_seen is not None and agent.last_seen > row.sent_at
        )

    @staticmethod
    async def held_since(db: AsyncSession, since: datetime) -> list[HeldByWindow]:
        """What windows held at `since` or after, the newest first."""
        return [
            HeldByWindow(hold, alert_name, trigger_type)
            for hold, alert_name, trigger_type in await MaintenanceHoldCRUD.list_since(
                db, since, limit=_MAX_HOLDS
            )
        ]

    @staticmethod
    async def described(
        db: AsyncSession, holds: Sequence[HeldByWindow]
    ) -> list[HeldNotice]:
        """Each as an answer says it."""
        checks = await CheckDependencyCRUD.names_of(
            db, {each.hold.check_id for each in holds if each.hold.check_id}
        )
        agents = await MaintenanceWindowCRUD.agent_names(
            db, {each.hold.agent_id for each in holds if each.hold.agent_id}
        )
        return [
            HeldNotice(
                held_since=each.hold.since,
                held_until=each.hold.released_at,
                alert_name=each.alert_name,
                about=(
                    checks.get(each.hold.check_id, "A deleted check")
                    if each.hold.check_id is not None
                    else agents.get(each.hold.agent_id or UUID(int=0), "An agent")
                ),
                check_id=each.hold.check_id,
                agent_id=each.hold.agent_id,
                held_by=maintenance_reason(each.hold.window_name),
            )
            for each in holds
        ]

    @staticmethod
    async def release(
        db: AsyncSession, holds: Collection[MaintenanceHold], now: datetime
    ) -> None:
        """End these."""
        await MaintenanceHoldCRUD.release(db, [hold.id for hold in holds], now)
