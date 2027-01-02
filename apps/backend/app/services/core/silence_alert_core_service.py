"""
Silence alerts - the alerts that fire on the ABSENCE of data.

`no_data` fires for a check that is expected to run (an active agent is
assigned it) but whose newest result is older than `missed_intervals` of its
interval (see `app.core.liveness`). `agent_offline` fires for an active agent
whose newest heartbeat is that late. No incoming result can drive either, so
the scheduler runs `evaluate_silence_alerts` every minute.

Each silence is an episode, recorded by the newest notification row for the
alert and its subject (check or agent): it notifies once, then follows the
alert's resend settings, and ends when data arrives after that row. A recovery
notification goes out then if the alert asks for one and the silence reached
somebody; otherwise its end is recorded as a suppressed row. The next silence
is a new episode. A silence that reached nobody is notified again while it
lasts (`AlertTellingCoreService`).

A silent check whose agents are all offline is the agent's silence, not the
check's: its episode is recorded under its own state key, SUPPRESSED, so a
dead agent with a hundred checks sends one agent_offline notification, not a
hundred no_data ones. A silence already open (notified) stays as it is while
its agent restarts, so its recovery still goes out.

A pass first decides, reading only, then records. The scheduled job records
each notification in its own transaction, as a `pending` notification row the
delivery worker sends (`NotificationDeliveryCoreService`), so a pass never
waits on a provider, and a pass cut short (the job's runtime limit) keeps the
rows it already recorded, which the next pass does not record again.

An agent may depend on a check another agent runs. Its silence is not told while that
check, or one above it, is down, nor until it has had time for a heartbeat once the check
is back (`ParentOutageCoreService.of_silence`): one suppressed row says what held it.

No silence is told before its whole threshold has passed since this server process
began: nothing could reach the server while it was down, so that time is not the agent's
silence or the check's.

A silence, or its end, of what a maintenance window covers is not recorded as a
notification: the pass notes that it was held (`MaintenanceHold`), and the first pass
after the window tells what still is.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import server_start
from app.core.alert_state import (
    AGENT_OFFLINE,
    AGENT_ONLINE,
    CHECK_REPORTING,
    CHECK_SILENT,
    CHECK_SUPPRESSED,
    PARENT_DOWN,
    RECOVERY_NOT_ANNOUNCED,
    told_as,
)
from app.core.datetime_utils import utc_now
from app.core.liveness import (
    DEFAULT_CHECK_INTERVAL_SECONDS,
    DEFAULT_MISSED_INTERVALS,
    MAX_MISSED_INTERVALS,
    agent_offline,
    heartbeat_interval,
    offline_at,
    silent_after,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.db import worker_session
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import AlertNews, AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.schemas.alert_schema import SendDecision, SilencePassCounts
from app.schemas.maintenance_cover_schema import Cover, HeldBy
from app.services.core.agent_assignment_core_service import (
    AgentAssignmentCoreService,
)
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.alert_hold_core_service import AlertHoldCoreService
from app.services.core.alert_resend_core_service import AlertResendCoreService
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from app.services.core.parent_outage_core_service import ParentOutageCoreService
from app.shared.credential_mask import mask_credentials
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.silence_alert")

_FRESH = SendDecision(send=True)


@dataclass(frozen=True, slots=True)
class _Notice:
    """One thing a pass decided to record: a notification to send (`context`
    set), or a row not to be sent (`suppressed`, why)."""

    alert_id: UUID
    state_key: str
    counter: str  # the SilencePassCounts field it counts toward
    check_id: UUID | None = None
    agent_id: UUID | None = None
    context: NotificationContext | None = None
    decision: SendDecision = _FRESH
    suppressed: str | None = None
    # The maintenance window that holds it: it is noted, not sent.
    held: HeldBy | None = None


@dataclass(frozen=True, slots=True)
class _HeldBefore:
    """What maintenance windows held at the last pass, by alert and subject, and those
    of it whose wait for the results measured inside the window is not over."""

    all: Mapping[tuple[UUID, UUID | None], HeldBy]
    settling: Mapping[tuple[UUID, UUID | None], HeldBy]


def _missed_intervals(alert: Alert) -> int:
    """The alert's `missed_intervals`, or the default when unset or unusable."""
    value = (alert.trigger_config or {}).get("missed_intervals")
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= MAX_MISSED_INTERVALS
    ):
        return value
    return DEFAULT_MISSED_INTERVALS


def _waited(threshold: timedelta, now: datetime) -> bool:
    """Whether the server has been there to hear for a whole `threshold` by `now`."""
    return now - server_start.STARTED_AT > threshold


def _agent_label(agent: Agent) -> str:
    """What a notification calls an agent."""
    return agent.agent_name or agent.hostname or str(agent.id)


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


class SilenceAlertCoreService:
    """Evaluates the no_data and agent_offline alerts."""

    @staticmethod
    @spanned()
    async def evaluate(db: AsyncSession) -> SilencePassCounts:
        """One pass over every enabled silence alert, on one session."""
        counts = SilencePassCounts()
        await SilenceAlertCoreService._end_unwatched_holds(db)
        notices = await SilenceAlertCoreService._decide(db, counts)
        for notice in notices:
            await SilenceAlertCoreService._record(db, notice, counts)
        await SilenceAlertCoreService._end_holds(db, notices)
        return counts

    @staticmethod
    @spanned()
    async def _end_unwatched_holds(db: AsyncSession) -> None:
        """End the holds of every alert that no longer watches their check."""
        if await AlertCoverageCRUD.all_holds(db):
            await AlertHoldCoreService.end_unwatched(
                db, await AgentAssignmentCoreService.assigned_agents_by_check(db)
            )

    @staticmethod
    @spanned()
    async def _decide(db: AsyncSession, counts: SilencePassCounts) -> list[_Notice]:
        """What this pass should record, reading only.

        Each alert is decided on its own: one that fails is logged and the
        others still go ahead.
        """
        alerts = await AlertCRUD.list_enabled_alerts_by_trigger(
            db, (AlertTriggerType.NO_DATA, AlertTriggerType.AGENT_OFFLINE)
        )
        if not alerts:
            return []

        now = utc_now()
        assigned = await AgentAssignmentCoreService.assigned_agents_by_check(db)
        cover = await MaintenanceCoverCoreService.cover(db, [now])
        before = await SilenceAlertCoreService._held_before(db, now)
        notices: list[_Notice] = []
        for alert in alerts:
            try:
                async with db.begin_nested():
                    if not await SilenceAlertCoreService._has_live_provider(db, alert):
                        # Nothing could be delivered or recorded, so no
                        # episode could ever be recorded either.
                        continue
                    counts.alerts += 1
                    if alert.trigger_type == AlertTriggerType.NO_DATA:
                        notices += await SilenceAlertCoreService._decide_no_data(
                            db, alert, assigned, now, counts, cover, before
                        )
                    else:
                        notices += await SilenceAlertCoreService._decide_agent_offline(
                            db, alert, assigned, now, counts, cover, before
                        )
            except Exception as exc:
                record_exception_in_span(exc)
                counts.failed += 1
                logger.exception(
                    "Silence alert evaluation failed",
                    extra={"alert_id": str(alert.id), "alert_name": alert.name},
                )
        return notices

    @staticmethod
    @spanned()
    async def _held_before(db: AsyncSession, now: datetime) -> _HeldBefore:
        """What windows held at the last pass."""
        holds = await MaintenanceHoldCoreService.of_silences(db)
        due = {hold.id for hold in await MaintenanceHoldCoreService.due(db, holds, now)}
        held = [
            (
                (hold.alert_id, hold.check_id or hold.agent_id),
                HeldBy(hold.window_id, hold.window_name, now, hold.agent_id),
                hold.id in due,
            )
            for hold in holds
        ]
        return _HeldBefore(
            all={subject: by for subject, by, _ in held},
            settling={subject: by for subject, by, is_due in held if not is_due},
        )

    @staticmethod
    @spanned()
    async def _end_holds(db: AsyncSession, notices: Sequence[_Notice]) -> None:
        """End what earlier passes held and this one does not."""
        held = {
            (notice.alert_id, notice.check_id or notice.agent_id)
            for notice in notices
            if notice.held is not None
        }
        await MaintenanceHoldCoreService.release(
            db,
            [
                hold
                for hold in await MaintenanceHoldCoreService.of_silences(db)
                if (hold.alert_id, hold.check_id or hold.agent_id) not in held
            ],
            utc_now(),
        )

    @staticmethod
    @spanned()
    async def _record(
        db: AsyncSession, notice: _Notice, counts: SilencePassCounts
    ) -> None:
        """Queue or record one decided notice."""
        if notice.held is not None:
            await MaintenanceHoldCoreService.note(
                db,
                notice.alert_id,
                notice.held,
                utc_now(),
                check_id=notice.check_id,
                agent_id=notice.agent_id,
            )
            counts.held += 1
            return
        if notice.suppressed is not None:
            mappings = await AlertCRUD.list_active_notif_mappings_for_alert(
                db, notice.alert_id
            )
            await AlertCRUD.add_notification_logs(
                db,
                [
                    NotificationLog(
                        alert_id=notice.alert_id,
                        notification_provider_id=mapping.notification_provider.id,
                        check_id=notice.check_id,
                        agent_id=notice.agent_id,
                        check_success=notice.state_key
                        in (CHECK_REPORTING, AGENT_ONLINE),
                        status=NotificationStatus.SUPPRESSED,
                        error_message=notice.suppressed,
                        notification_hash=notice.state_key,
                        sent_at=utc_now(),
                    )
                    for mapping in mappings
                ],
            )
            counts.suppressed += 1
            return

        if notice.context is None:
            return
        decision = await AlertResendCoreService.with_room(
            db, notice.alert_id, notice.decision
        )
        if not decision.send:
            return
        written = await AlertEvaluationCoreService.queue_for_providers(
            db,
            notice.alert_id,
            notice.context,
            decision,
            state_key=notice.state_key,
            check_id=notice.check_id,
            agent_id=notice.agent_id,
        )
        if not written:
            return
        setattr(counts, notice.counter, getattr(counts, notice.counter) + 1)
        logger.info(
            "Silence alert notified",
            extra={
                "alert_id": str(notice.alert_id),
                "check_id": str(notice.check_id) if notice.check_id else None,
                "agent_id": str(notice.agent_id) if notice.agent_id else None,
                "state": notice.state_key,
                "is_resend": decision.is_resend,
            },
        )

    @staticmethod
    @spanned()
    async def _has_live_provider(db: AsyncSession, alert: Alert) -> bool:
        mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert.id)
        return bool(mappings)

    # ── no_data ──────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def _decide_no_data(
        db: AsyncSession,
        alert: Alert,
        assigned: Sequence[tuple[Check, list[Agent], list[Agent]]],
        now: datetime,
        counts: SilencePassCounts,
        cover: Cover,
        before: _HeldBefore,
    ) -> list[_Notice]:
        pairs = AlertCoverageCoreService.pairs_among(
            alert, [check for check, _, _ in assigned]
        )
        # Only checks some active agent is to run: a disabled check, or one
        # whose agents are all paused, is not expected to report.
        targets = [
            (c, agents, pool)
            for c, agents, pool in assigned
            if c.id in pairs and agents
        ]
        if not targets:
            return []

        missed = _missed_intervals(alert)
        check_ids = [check.id for check, _, _ in targets]
        last_rows = await AlertCRUD.last_notifications_by_subject(
            db, alert.id, check_ids=check_ids
        )
        # Bounded by the thresholds alone: an old episode never widens the
        # read for every check of the alert.
        since = min(
            now - silent_after(c.interval_seconds, missed) for c, _, _ in targets
        )
        latest = await CheckResultCRUD.latest_result_times(db, check_ids, since)
        # A slow clock stamps its results old: read by the server's clock.
        by_slow_clocks = await CheckResultCRUD.slow_clock_result_times(
            db,
            [
                (check.id, agent.id)
                for check, _, pool in targets
                for agent in pool
                if agent.clock_behind_seconds is not None
            ],
            now,
        )
        for check_id, at in by_slow_clocks.items():
            latest[check_id] = max(latest.get(check_id, at), at)
        held = await AlertCoverageCRUD.held_checks(db, alert.id)
        # A held check with no result in that window: when it last reported says
        # whether it fell silent before the alert came to cover it.
        last_reported = await CheckResultCRUD.newest_result_times(
            db, [check_id for check_id in held if check_id not in latest]
        )

        notices: list[_Notice] = []
        silent: list[
            tuple[
                Check,
                list[Agent],
                SendDecision,
                datetime | None,
            ]
        ] = []
        for check, agents, pool in targets:
            last_result = latest.get(check.id)
            last_row = last_rows.get(check.id)
            threshold = silent_after(check.interval_seconds, missed)
            covered_by = cover.holds_check(check.id, now)
            held_by = covered_by or before.settling.get((alert.id, check.id))
            mapping = pairs[check.id]
            # What a window held of a pair snoozed since waits for the snooze's end too.
            owed = (
                before.all.get((alert.id, check.id))
                if mapping and mapping.snoozed_until and mapping.snoozed_until > now
                else None
            )
            recovery = _Notice(
                alert_id=alert.id,
                state_key=CHECK_REPORTING,
                counter="recovered",
                check_id=check.id,
                context=SilenceAlertCoreService._check_context(
                    alert, check, agents, message=None, recovered=True
                ),
            )
            # A distributed check that moved off an offline agent is the new
            # agent's once it can know: it learns at its next heartbeat after
            # the move, so it gets a full threshold from then.
            expected_from = last_result or check.created_at
            moved_at = AgentAssignmentCoreService.handed_over_at(
                check, AgentAssignmentCoreService.runners(check, pool), now
            )
            if moved_at is not None:
                learned_by = moved_at + timedelta(seconds=heartbeat_interval(agents[0]))
                expected_from = max(expected_from, learned_by)
            if expected_from >= now - threshold or not _waited(threshold, now):
                if (
                    last_row is not None
                    and last_row.notification_hash in told_as(CHECK_SILENT)
                    and last_result is not None
                    and last_result > last_row.sent_at
                ):
                    notices.append(
                        await SilenceAlertCoreService._end_of(
                            db, alert, last_row, recovery, covered_by or owed
                        )
                    )
                continue

            counts.silent_checks += 1
            if mapping and mapping.snoozed_until and mapping.snoozed_until > now:
                if owed is not None:
                    notices.append(
                        _Notice(
                            alert_id=alert.id,
                            state_key=CHECK_SILENT,
                            counter="held",
                            check_id=check.id,
                            held=owed,
                        )
                    )
                continue
            held_since = held.get(check.id)
            reported = max(
                expected_from, last_reported.get(check.id) or check.created_at
            )
            if held_since is not None and reported + threshold < held_since:
                # Silent since before the alert came to cover it.
                continue

            in_episode = await SilenceAlertCoreService._episode_open(
                db, check, last_row, last_result
            )
            if (
                last_row is not None
                and not in_episode
                and (alert.id, check.id) in before.all
                and last_row.notification_hash in told_as(CHECK_SILENT)
            ):
                # It reported inside the window, and is silent again.
                notices.append(
                    await SilenceAlertCoreService._end_of(
                        db, alert, last_row, recovery, covered_by
                    )
                )
            offline = [
                a for a in agents if agent_offline(a, now, DEFAULT_MISSED_INTERVALS)
            ]
            if len(offline) == len(agents):
                # The agents' silence. An open episode (notified or already
                # suppressed) stays as it is.
                if not in_episode and held_by is None:
                    names = ", ".join(map(_agent_label, offline))
                    notices.append(
                        _Notice(
                            alert_id=alert.id,
                            state_key=CHECK_SUPPRESSED,
                            counter="suppressed",
                            check_id=check.id,
                            suppressed=f"Suppressed: agent offline ({names})",
                        )
                    )
                continue

            if in_episode and last_row and last_row.notification_hash == CHECK_SILENT:
                decision = await AlertResendCoreService.decide(db, alert, last_row)
            else:
                # First contact, an alert switched on again, or a suppressed
                # silence that outlived its agent's outage: now the check's own.
                decision = _FRESH
            if not decision.send:
                continue
            if held_by is not None:
                notices.append(
                    _Notice(
                        alert_id=alert.id,
                        state_key=CHECK_SILENT,
                        counter="held",
                        check_id=check.id,
                        held=held_by,
                    )
                )
                continue
            silent.append((check, agents, decision, last_result))

        # A first notice for a check silent longer than the look-back window
        # finds out when it last reported, for the message: one read for all.
        undated = [
            check.id
            for check, _, decision, last_result in silent
            if last_result is None and not decision.is_resend
        ]
        newest = await CheckResultCRUD.newest_result_times(db, undated)
        for check, agents, decision, last_result in silent:
            last_result = last_result or newest.get(check.id)
            age = now - (last_result or check.created_at)
            notices.append(
                _Notice(
                    alert_id=alert.id,
                    state_key=CHECK_SILENT,
                    counter="notified",
                    check_id=check.id,
                    decision=decision,
                    context=SilenceAlertCoreService._check_context(
                        alert,
                        check,
                        agents,
                        message=(
                            f"No results for {_ago(age)} (expected every "
                            f"{check.interval_seconds or DEFAULT_CHECK_INTERVAL_SECONDS} s)"
                            if last_result
                            else f"No results since it was created {_ago(age)} ago"
                        ),
                    ),
                )
            )
        return notices

    @staticmethod
    @spanned()
    async def _end_of(
        db: AsyncSession,
        alert: Alert,
        last_row: NotificationLog,
        recovery: _Notice,
        held: HeldBy | None,
    ) -> _Notice:
        """The end of the silence `last_row` records, told by `recovery`: held with
        the window, or recorded as not announced when nobody is owed it."""
        if await SilenceAlertCoreService._tells_recovery(db, alert, last_row):
            return replace(recovery, held=held)
        return replace(recovery, suppressed=RECOVERY_NOT_ANNOUNCED)

    @staticmethod
    @spanned()
    async def _tells_recovery(
        db: AsyncSession, alert: Alert, last_row: NotificationLog
    ) -> bool:
        """Whether the end of the silence `last_row` records is notified: the
        alert asks for it, and the silence reached somebody or may have."""
        return alert.notify_on_recovery and await AlertTellingCoreService.was_told(
            db, alert, last_row
        )

    @staticmethod
    @spanned()
    async def _episode_open(
        db: AsyncSession,
        check: Check,
        last_row: NotificationLog | None,
        last_result: datetime | None,
    ) -> bool:
        """Whether `last_row` records a silence of `check` that no result has
        ended since (one told of before the alert was switched on again, too)."""
        if last_row is None or last_row.notification_hash not in (
            told_as(CHECK_SILENT) | {CHECK_SUPPRESSED}
        ):
            return False
        if last_result is not None and last_result > last_row.sent_at:
            return False
        # One probe for anything stamped after the row, outside the threshold
        # window: it would mean the check reported in between.
        return (
            await CheckResultCRUD.newest_result_after(db, check.id, last_row.sent_at)
            is None
        )

    @staticmethod
    def _check_context(
        alert: Alert,
        check: Check,
        agents: Sequence[Agent],
        *,
        message: str | None,
        recovered: bool = False,
    ) -> NotificationContext:
        agent = agents[0] if len(agents) == 1 else None
        return NotificationContext(
            check_name=check.display_name,
            check_type=check.check_type,
            target=mask_credentials(check.target),
            agent_id=agent.id if agent else None,
            agent_name=(agent.agent_name or agent.hostname) if agent else None,
            status="success" if recovered else "no_data",
            news=AlertNews.REPORTING if recovered else AlertNews.NO_DATA,
            success=recovered,
            timestamp=utc_now().isoformat(),
            error_message=message,
            viewer_error=message,
            alert_name=alert.name,
            alert_description=alert.description,
            is_recovery=recovered,
            custom_subject=alert.custom_subject,
            custom_message=alert.custom_message,
        )

    # ── agent_offline ────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def _decide_agent_offline(
        db: AsyncSession,
        alert: Alert,
        assigned: Sequence[tuple[Check, list[Agent], list[Agent]]],
        now: datetime,
        counts: SilencePassCounts,
        cover: Cover,
        before: _HeldBefore,
    ) -> list[_Notice]:
        """The agents this alert covers: every active agent any of its checks
        may run on, so an agent whose distributed checks moved to another
        while it is offline is still watched."""
        pairs = AlertCoverageCoreService.pairs_among(
            alert, [check for check, _, _ in assigned]
        )
        held_checks = await AlertCoverageCRUD.held_checks(db, alert.id)
        agents: dict[UUID, Agent] = {}
        # Each agent the alert came to cover at an instant, through every one
        # of its checks: held for an outage that began before.
        held: dict[UUID, datetime | None] = {}
        for check, _, check_agents in assigned:
            if check.id not in pairs:
                continue
            since = held_checks.get(check.id)
            for agent in check_agents:
                known = held.get(agent.id) if agent.id in agents else since
                held[agent.id] = min(known, since) if known and since else None
                agents[agent.id] = agent
        if not agents:
            return []

        missed = _missed_intervals(alert)
        last_rows = await AlertCRUD.last_notifications_by_subject(
            db, alert.id, agent_ids=list(agents)
        )
        notices: list[_Notice] = []
        for agent in agents.values():
            last_row = last_rows.get(agent.id)
            last = agent.last_seen
            covered_by = cover.holds_agent(agent.id, now)
            held_by = covered_by or before.settling.get((alert.id, agent.id))
            told_offline = (
                last_row
                if last_row is not None
                and last_row.notification_hash in told_as(AGENT_OFFLINE)
                and last is not None
                and last > last_row.sent_at
                else None
            )
            recovery = _Notice(
                alert_id=alert.id,
                state_key=AGENT_ONLINE,
                counter="recovered",
                agent_id=agent.id,
                context=SilenceAlertCoreService._agent_context(
                    alert, agent, message=None, recovered=True
                ),
            )
            threshold = silent_after(heartbeat_interval(agent), missed)
            if not agent_offline(agent, now, missed) or not _waited(threshold, now):
                if told_offline is not None:
                    notices.append(
                        await SilenceAlertCoreService._end_of(
                            db, alert, told_offline, recovery, covered_by
                        )
                    )
                continue

            counts.offline_agents += 1
            since = held[agent.id]
            if since is not None and offline_at(agent, missed) < since:
                # Offline since before the alert came to cover it.
                continue
            in_episode = (
                last_row is not None
                and last_row.notification_hash == AGENT_OFFLINE
                and (last is None or last <= last_row.sent_at)
            )
            decision = (
                await AlertResendCoreService.decide(db, alert, last_row)
                if in_episode and last_row
                else _FRESH
            )
            if not decision.send:
                continue
            if held_by is not None:
                notices.append(
                    _Notice(
                        alert_id=alert.id,
                        state_key=AGENT_OFFLINE,
                        counter="held",
                        agent_id=agent.id,
                        held=held_by,
                    )
                )
                continue
            if told_offline is not None and (alert.id, agent.id) in before.all:
                # It was back inside the window, and is offline again.
                notices.append(
                    await SilenceAlertCoreService._end_of(
                        db, alert, told_offline, recovery, None
                    )
                )
            above = await ParentOutageCoreService.of_silence(db, agent, now)
            if above is not None:
                # One row a silence; none for one told of, whose reminders wait.
                if not in_episode and not await AlertCRUD.held_for_parent_since(
                    db, alert.id, agent.id, agent.last_seen
                ):
                    notices.append(
                        _Notice(
                            alert_id=alert.id,
                            state_key=PARENT_DOWN,
                            counter="suppressed",
                            agent_id=agent.id,
                            suppressed=f"Suppressed: {above.told()}",
                        )
                    )
                continue

            notices.append(
                _Notice(
                    alert_id=alert.id,
                    state_key=AGENT_OFFLINE,
                    counter="notified",
                    agent_id=agent.id,
                    decision=decision,
                    context=SilenceAlertCoreService._agent_context(
                        alert,
                        agent,
                        message=(
                            f"No heartbeat for {_ago(now - last)} "
                            f"(expected every {heartbeat_interval(agent)} s)"
                            if last
                            else "No heartbeat since it was approved"
                        ),
                    ),
                )
            )
        return notices

    @staticmethod
    def _agent_context(
        alert: Alert,
        agent: Agent,
        *,
        message: str | None,
        recovered: bool = False,
    ) -> NotificationContext:
        name = _agent_label(agent)
        return NotificationContext(
            check_name=f"Agent {name}",
            check_type="agent",
            target=agent.hostname or name,
            agent_id=agent.id,
            agent_name=agent.agent_name or agent.hostname,
            status="success" if recovered else "offline",
            news=AlertNews.ONLINE if recovered else AlertNews.OFFLINE,
            success=recovered,
            timestamp=utc_now().isoformat(),
            error_message=message,
            viewer_error=message,
            alert_name=alert.name,
            alert_description=alert.description,
            is_recovery=recovered,
            custom_subject=alert.custom_subject,
            custom_message=alert.custom_message,
        )


async def evaluate_silence_alerts() -> dict[str, int]:
    """Scheduler job: decide in one session, then record each notice in its own,
    so each notice's rows commit before the next notice is recorded."""
    counts = SilencePassCounts()
    async with worker_session() as db:
        await SilenceAlertCoreService._end_unwatched_holds(db)
    async with worker_session() as db:
        notices = await SilenceAlertCoreService._decide(db, counts)
    for notice in notices:
        async with worker_session() as db:
            await SilenceAlertCoreService._record(db, notice, counts)
    async with worker_session() as db:
        await SilenceAlertCoreService._end_holds(db, notices)
    return counts.as_dict()
