"""
Maintenance holds - what a window kept from being sent, and when that ends.

A notification decided while a window covers its subject is not written: a row would
make the outage look told. The hold recorded instead names the window, for the answers
that say what happened, and stays open until the subject is judged again: soon after no
window covers it any longer, whether the window closed, was changed, was ended early or
was deleted. A hold of something that ended inside the window ends with it.

One of an alert a silence pass judges (`no_data`, `agent_offline`) is ended by the
first pass that no longer holds it; every other by the alert decision worker
(`AlertDecisionCoreService.judge_released`), once a result says how its check is now
(`spoken_for`): a check switched off, or whose agent is held out, over the window's end
is owed what was held until it runs again. One whose alert is snoozed for the check as
its window closes waits for the end of the snooze too, and the alert judges nothing of the
check until then: what was held is still owed.
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_coverage_crud import SILENCE_TRIGGERS
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.crud.maintenance_window_crud import (
    MaintenanceHoldCRUD,
    MaintenanceWindowCRUD,
)
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.models.check_model import Check
from app.models.enum_model import AgentApprovalStatus, CheckType
from app.models.maintenance_window_model import MaintenanceHold
from app.models.notification_log_model import NotificationLog
from app.schemas.insight_schema import HeldNotice
from app.schemas.maintenance_cover_schema import (
    AgentPayload,
    Cover,
    HeldBy,
    HeldByWindow,
    SpokenFor,
    maintenance_reason,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.maintenance_hold")

# How long after a window stops holding something it is judged, beside the report interval
# of the agents that measure it: the results measured inside are in by then, so an outage
# whose end they saw is not told. A result measured after is judged at once, as any.
SETTLE = timedelta(seconds=20)
REPORT_INTERVAL_SECONDS = 10
# How long one waits for an agent not heard since: it was cut off, and may come back with
# results from inside the window. Then it is judged as it was last seen.
UNHEARD = timedelta(minutes=5)
# The most holds one answer is made from.
_MAX_HOLDS = 5_000


class MaintenanceHoldCoreService:
    """Records what windows held and finds what is due to be judged again."""

    @staticmethod
    @spanned(ids=("agent_id", "check_id", "alert_id"))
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
    @spanned()
    async def keep_for(
        db: AsyncSession, holds: Sequence[MaintenanceHold], agent_ids: Collection[UUID]
    ) -> None:
        """Keep, of `holds` that are judged now, what each of these agents last said of
        the check before it was changed: it is no news until the agent speaks again."""
        kept = {
            (hold.alert_id, hold.check_id, agent_id): hold
            for hold in holds
            for agent_id in agent_ids
        }
        for (alert_id, check_id, agent_id), hold in kept.items():
            await MaintenanceHoldCRUD.add(
                db,
                MaintenanceHold(
                    alert_id=alert_id,
                    check_id=check_id,
                    agent_id=agent_id,
                    window_id=hold.window_id,
                    window_name=hold.window_name,
                    since=hold.since,
                    uncovered_at=hold.uncovered_at,
                ),
            )

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def end_for(db: AsyncSession, alert_id: UUID, check_id: UUID) -> None:
        """End what is held of an alert about a check: it is over, and nobody is owed
        a word of it."""
        holds = await MaintenanceHoldCRUD.open_of_pair(db, alert_id, check_id, None)
        await MaintenanceHoldCRUD.release(db, [hold.id for hold in holds], utc_now())

    @staticmethod
    @spanned()
    async def due(
        db: AsyncSession, holds: Sequence[MaintenanceHold], now: datetime
    ) -> list[MaintenanceHold]:
        """Those of `holds` that are to be judged again now: no window has held them for
        long enough that the results measured inside it are in. An agent's silence waits
        for none: its heartbeat would be in.

        When a window stopped holding each is noted as it is first seen, so a window
        that closed, one changed and one deleted are the same. An agent is given its
        own report interval and `SETTLE`; one not heard since is waited for as long as
        `UNHEARD`, since it may have seen the end of what was held.
        """
        if not holds:
            return []
        check_ids = {hold.check_id for hold in holds if hold.check_id}
        cover = await MaintenanceCoverCoreService.cover(
            db, [now], check_ids, {hold.agent_id for hold in holds if hold.agent_id}
        )
        covered: list[MaintenanceHold] = []
        free: list[MaintenanceHold] = []
        for hold in holds:
            held = (hold.check_id and cover.holds_check(hold.check_id, now)) or (
                hold.agent_id and cover.holds_agent(hold.agent_id, now)
            )
            (covered if held else free).append(hold)
        await MaintenanceHoldCRUD.set_uncovered(
            db, [hold.id for hold in covered if hold.uncovered_at], None
        )
        await MaintenanceHoldCRUD.set_uncovered(
            db, [hold.id for hold in free if hold.uncovered_at is None], now
        )
        silences = [hold for hold in free if hold.check_id is None]
        waited = [
            hold
            for hold in free
            if hold.check_id and hold.uncovered_at and hold.uncovered_at < now
        ]
        if not waited:
            return silences
        runners = await MaintenanceCoverCoreService.runners(
            db, {hold.check_id for hold in waited if hold.check_id}
        )
        agents = await MaintenanceWindowCRUD.reporting_agents(
            db,
            {agent_id for running in runners.values() for agent_id in running}
            | {hold.agent_id for hold in waited if hold.agent_id},
            since=min(hold.uncovered_at or now for hold in waited),
        )

        def ready(hold: MaintenanceHold) -> bool:
            since = hold.uncovered_at or now
            if now >= since + UNHEARD:
                return True
            speaking = (
                [hold.agent_id]
                if hold.agent_id
                else runners.get(hold.check_id or hold.id, [])
            )
            for last_heard, report_interval in (
                agents[agent_id] for agent_id in speaking if agent_id in agents
            ):
                batch = timedelta(seconds=report_interval or REPORT_INTERVAL_SECONDS)
                if (
                    last_heard is None
                    or last_heard < since
                    or now < since + batch + SETTLE
                ):
                    return False
            return now >= since + SETTLE

        return [*silences, *(hold for hold in waited if ready(hold))]

    @staticmethod
    @spanned(ids=("check_id",))
    async def of_check(
        db: AsyncSession, check_id: UUID
    ) -> tuple[list[MaintenanceHold], frozenset[UUID]]:
        """What is still held about a check, of the alerts judged on its results, and
        the alerts snoozed for it with something held: theirs is left out, and waits."""
        holds = await MaintenanceHoldCRUD.open_holds(
            db, SILENCE_TRIGGERS, others=True, check_ids=[check_id]
        )
        awake = await MaintenanceHoldCoreService._awake(db, holds, utc_now())
        return awake, frozenset(hold.alert_id for hold in holds if hold not in awake)

    @staticmethod
    @spanned()
    async def _awake(
        db: AsyncSession, holds: Sequence[MaintenanceHold], now: datetime
    ) -> list[MaintenanceHold]:
        """Those of `holds` whose alert is not snoozed for their check."""
        snoozed = await MaintenanceHoldCRUD.snoozed(
            db, [hold.id for hold in holds], now
        )
        return [hold for hold in holds if hold.id not in snoozed]

    @staticmethod
    @spanned()
    async def of_silences(db: AsyncSession) -> Sequence[MaintenanceHold]:
        """What is still held of the alerts a silence pass judges."""
        return await MaintenanceHoldCRUD.open_holds(db, SILENCE_TRIGGERS)

    @staticmethod
    @spanned()
    async def checks_released(db: AsyncSession, now: datetime) -> list[UUID]:
        """The checks with a notification that was held and no longer is."""
        # The silence pass, each minute, judges its own: seen here, their wait begins now.
        await MaintenanceHoldCoreService.due(
            db, await MaintenanceHoldCoreService.of_silences(db), now
        )
        holds = await MaintenanceHoldCRUD.open_holds(db, SILENCE_TRIGGERS, others=True)
        # An agent's silence, of an alert that was given another trigger since: neither
        # judges it any longer.
        await MaintenanceHoldCoreService.release(
            db, [hold for hold in holds if hold.check_id is None], now
        )
        due = await MaintenanceHoldCoreService.due(
            db, [hold for hold in holds if hold.check_id is not None], now
        )
        spoken = await MaintenanceHoldCRUD.spoken_for(db, [hold.id for hold in due])
        awake = await MaintenanceHoldCoreService._awake(
            db, [hold for hold in due if hold.id in spoken], now
        )
        return list(dict.fromkeys(hold.check_id for hold in awake if hold.check_id))

    @staticmethod
    @spanned()
    async def spoken_for(db: AsyncSession, check: Check) -> SpokenFor | None:
        """Whose results say how the check is now, and since when: those of the active
        agents that run it, measured since it was last changed (moved, enabled, given
        another target). None when it is disabled, or no active agent runs it, or it is
        a heartbeat waited for afresh."""
        if not check.enabled:
            return None
        if check.check_type == CheckType.HEARTBEAT:
            # Its job calls the server: its last word stands, whatever was edited, until
            # it is switched off and on.
            beat = (await HeartbeatCRUD.get_many(db, [check.id])).get(check.id)
            if beat is None or beat.last_success is None:
                return None
            return SpokenFor(frozenset({check.agent_id}), None)
        running = await AgentAssignmentCoreService.agents_running(db, check)
        active = {agent.id for agent in await AgentCRUD.list_active_unloaded(db)}
        speaking = active.intersection(running)
        return SpokenFor(frozenset(speaking), check.updated_at) if speaking else None

    @staticmethod
    def settling(
        holds: Sequence[MaintenanceHold], running: Collection[UUID]
    ) -> frozenset[UUID]:
        """The agents whose last word of a check was held, and is not judged yet: what
        they last reported is no news before it is."""
        return frozenset(
            agent_id
            for hold in holds
            for agent_id in ([hold.agent_id] if hold.agent_id else running)
        )

    @staticmethod
    def found_by(row: NotificationLog) -> UUID | None:
        """The agent whose result a queued notification tells of, as its payload
        names it; None when it does not, or not in a way this release reads."""
        try:
            return AgentPayload.model_validate(row.payload or {}).agent_id
        except ValidationError:
            return None

    @staticmethod
    @spanned()
    async def holding_row(
        db: AsyncSession, row: NotificationLog, cover: Cover, now: datetime
    ) -> str | None:
        """The name of the window that holds a notification decided before, at its
        delivery; None when none does.

        One held once waits, too, until its check is judged again: whether what it
        tells of ended meanwhile is known then (`over`)."""
        by_result = row.alert.trigger_type not in SILENCE_TRIGGERS
        # What was decided since on a result no window holds: the check speaks from
        # elsewhere, so this row's news is sent before it, or gives way to it.
        followed = bool(cover or row.held_by) and (
            await NotificationLogCRUD.followed(db, row)
        )
        if row.check_id is None:
            held = cover.holds_agent(row.agent_id, now) if row.agent_id else None
        else:
            held = cover.holds_check(row.check_id, now)
            teller = MaintenanceHoldCoreService.found_by(row)
            if held is None and teller is not None and not followed:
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
        if row.held_by is not None and not followed:
            waits = [
                hold
                for hold in await MaintenanceHoldCRUD.open_of_pair(
                    db, row.alert_id, row.check_id, row.agent_id
                )
                # Past that, one of a check that nothing speaks for: `over` judges it.
                if hold.uncovered_at is None or now < hold.uncovered_at + UNHEARD
            ]
            return row.held_by if waits else None
        return None

    @staticmethod
    @spanned()
    async def over(db: AsyncSession, row: NotificationLog) -> bool:
        """Whether what a held row tells of ended, or gave way to other news, before
        the row could be delivered. A recovery stays true."""
        if (row.payload or {}).get("is_recovery"):
            return False
        if await NotificationLogCRUD.followed(db, row):
            return True
        if row.platform_problem_id is not None:
            problem = await PlatformProblemCRUD.get(db, row.platform_problem_id)
            return problem is None or problem.ended_at is not None
        if row.check_id is not None:
            check = await CheckCRUD.get_by_id(db, row.check_id)
            spoken_for = (
                await MaintenanceHoldCoreService.spoken_for(db, check)
                if check is not None
                else None
            )
            if spoken_for is None or (
                row.check_result_timestamp is not None
                and not spoken_for.by(
                    MaintenanceHoldCoreService.found_by(row),
                    row.check_result_timestamp,
                )
            ):
                return True
        if row.alert.trigger_type not in SILENCE_TRIGGERS:
            return False
        if row.check_id is not None:
            newest = await CheckResultCRUD.newest_result_after(
                db, row.check_id, row.sent_at
            )
            return newest is not None
        agent = (
            await AgentCRUD.get_by_id(db, row.agent_id)
            if row.agent_id is not None
            else None
        )
        if agent is None or agent.approval_status != AgentApprovalStatus.ACTIVE:
            return True
        return agent.last_seen is not None and agent.last_seen > row.sent_at

    @staticmethod
    @spanned()
    async def held_since(db: AsyncSession, since: datetime) -> list[HeldByWindow]:
        """What windows held at `since` or after, the newest first."""
        return [
            HeldByWindow(hold, alert_name, trigger_type)
            for hold, alert_name, trigger_type in await MaintenanceHoldCRUD.list_since(
                db, since, limit=_MAX_HOLDS
            )
        ]

    @staticmethod
    @spanned()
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
                held_until=each.hold.ended_at,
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
    @spanned()
    async def release(
        db: AsyncSession, holds: Collection[MaintenanceHold], now: datetime
    ) -> None:
        """End these."""
        await MaintenanceHoldCRUD.release(db, [hold.id for hold in holds], now)
