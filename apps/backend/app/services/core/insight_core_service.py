"""
Insight core service - answers that read across checks, agents and alerts.

`what_happened` is the outages since a moment and what was sent about each,
`fleet_health` what needs a look now, and `explain_alerts` whether an outage of one
check would be told, to whom, and what holds it back. Each only reads, and shows its
caller what their role may read: a viewer reads an error as they do a check's results.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import clock_refusing, future_refusal_recent, shown_minutes
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live, silent_after
from app.core.target_origin import masked_error
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.outage_history_crud import AggregateRow, OutageHistoryCRUD
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import (
    AgentApprovalStatus,
    AlertTriggerType,
    AssignmentMode,
    CheckHealthStatus,
    NotificationStatus,
    OutageState,
    UserRole,
)
from app.schemas.insight_schema import (
    AgentInTrouble,
    DownCheck,
    ExplainedAlert,
    ExplainedAlerts,
    FlappingCheck,
    FleetHealth,
    NotifiedProvider,
    Outage,
    SentNotice,
    SilentCheck,
    SlowCheck,
    WhatHappened,
)
from app.schemas.notification_log_schema import NotificationLogEntry
from app.services.core.admin_notification_core_service import shown_log_entry
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.notification_log_core_service import NotificationLogCoreService

# The most runs of failures, and notifications, one answer is made from.
_MAX_RUNS = 5_000
_MAX_NOTICES = 1_000
# The most notifications listed that are about no outage.
_MAX_OTHER_NOTICES = 50
# The most checks or agents each list of the fleet's health names.
_LISTED = 100
# The most alerts judged against one check.
_MAX_ALERTS = 1_000

# The triggers an outage fires, and what each of the others tells of instead.
_OUTAGE_TRIGGERS = frozenset(
    {AlertTriggerType.STATUS_CHANGE, AlertTriggerType.REPEATED_FAILURE}
)
_TELLS_OF = {
    AlertTriggerType.THRESHOLD: "slow answers",
    AlertTriggerType.SSL_CERT_EXPIRY: "a certificate near its expiry",
    AlertTriggerType.NO_DATA: "a check that stopped reporting",
    AlertTriggerType.AGENT_OFFLINE: "an agent gone silent",
}

# Flapping: this many outages in this long.
FLAPPING_OUTAGES = 3
FLAPPING_WINDOW = timedelta(hours=6)
# Slower than usual: over the last hour, twice the mean of the week before and this
# much more, each read from enough results to mean something.
SLOW_FACTOR = 2.0
SLOW_BY_MS = 50.0
_RECENT = timedelta(hours=1)
_USUAL = timedelta(days=7)
_ENOUGH_RESULTS = 5
_ENOUGH_HOURS = 6
# How far back a down check's last success is looked for.
_LAST_SUCCESS_WITHIN = timedelta(days=30)

# The longest error an answer quotes: the result holds the whole of it.
_ERROR_LENGTH = 300


@dataclass
class _Span:
    """An outage as it is put together from the runs of its agents. `until` is what
    a later run is joined to it by: None while an agent still reports failures."""

    check: Check
    started_at: datetime
    last_failed_at: datetime
    failures: int
    began_earlier: bool
    ended_at: datetime | None
    until: datetime | None
    notices: list[SentNotice] = field(default_factory=list)

    def join(self, run: _Span) -> None:
        """Take in a run that began before this outage was over."""
        self.last_failed_at = max(self.last_failed_at, run.last_failed_at)
        self.failures += run.failures
        self.began_earlier |= run.began_earlier
        self.until = _later(self.until, run.until)
        ends = [end for end in (self.ended_at, run.ended_at) if end is not None]
        self.ended_at = max(ends) if ends and self.until is not None else None


def _later(one: datetime | None, other: datetime | None) -> datetime | None:
    """The later of two ends, none being later than any."""
    return None if one is None or other is None else max(one, other)


def _run_span(run: AggregateRow, check: Check, now: datetime) -> _Span:
    """One agent's run of failures. One nothing ended goes on only while its agent
    may still report: an agent retired, or cut off, while failing left it there."""
    silent = silent_after(check.interval_seconds) + timedelta(
        seconds=check.agent.clock_behind_seconds or 0
    )
    goes_on = run.ended_at is None and now - run.last_failed_at <= silent
    return _Span(
        check=check,
        started_at=run.started_at,
        last_failed_at=run.last_failed_at,
        failures=run.failures,
        began_earlier=run.began_earlier,
        ended_at=run.ended_at,
        until=None if goes_on else run.ended_at or run.last_failed_at,
    )


def _spans(
    runs: Sequence[AggregateRow], checks: Mapping[UUID, Check], now: datetime
) -> dict[UUID, list[_Span]]:
    """Each check's outages, newest first: runs of its agents that overlap are one."""
    spans: dict[UUID, list[_Span]] = defaultdict(list)
    for run in sorted(runs, key=lambda r: r.started_at):
        check = checks.get(run.check_id)
        if check is None:
            continue
        span = _run_span(run, check, now)
        of_check = spans[check.id]
        if of_check and (
            of_check[0].until is None or span.started_at <= of_check[0].until
        ):
            of_check[0].join(span)
        else:
            of_check.insert(0, span)
    return spans


def _span_told(spans: Sequence[_Span], entry: NotificationLogEntry) -> _Span | None:
    """Which of a check's outages, newest first, a notification is about: the last one
    begun by the result it was decided on, whenever that reached the server. None for
    an alert that tells of something else (`_OUTAGE_TRIGGERS`)."""
    if entry.trigger_type not in _OUTAGE_TRIGGERS:
        return None
    decided_on = entry.check_result_timestamp or entry.sent_at
    return next((span for span in spans if span.started_at <= decided_on), None)


class InsightCoreService:
    """Reads what happened, how the fleet is, and why an alert would tell."""

    # ── What happened ───────────────────────────────────────────────────────

    @staticmethod
    async def what_happened(
        db: AsyncSession, role: UserRole, hours: int, *, limit: int
    ) -> WhatHappened:
        """The outages of the last `hours`, the newest `limit` of them listed, and
        what alerts sent about each and besides."""
        now = utc_now()
        since = now - timedelta(hours=hours)
        runs = await OutageHistoryCRUD.failure_runs(db, since, limit=_MAX_RUNS)
        failed = {run.check_id for run in runs}
        checks = {
            check.id: check
            for check in await CheckCoreService.get_checks_by_ids(db, list(failed))
        }
        by_check = _spans(runs, checks, now)
        for span in await InsightCoreService._down_since_before(db, failed, now):
            by_check[span.check.id] = [span]
        spans = sorted(
            (span for of_check in by_check.values() for span in of_check),
            key=lambda span: span.started_at,
            reverse=True,
        )
        listed = spans[:limit]
        ids = list({span.check.id for span in listed})

        # Those of the listed outages are read apart, so none is lost in a flood.
        about, told = await NotificationLogCoreService.get_logs_paginated(
            db, since=since, check_ids=ids, limit=_MAX_RUNS
        )
        for entry in about:
            of_check = by_check.get(entry.check_id, []) if entry.check_id else []
            if (outage := _span_told(of_check, entry)) is not None:
                outage.notices.append(InsightCoreService._notice(entry, role))
        newest, _ = await NotificationLogCoreService.get_logs_paginated(
            db, since=since, limit=_MAX_NOTICES
        )
        others = [
            InsightCoreService._notice(entry, role)
            for entry in newest
            if entry.check_id is None
            or _span_told(by_check.get(entry.check_id, []), entry) is None
        ]

        current = await CheckResultCoreService.get_current_results_batch(db, ids)
        failures = await OutageHistoryCRUD.results_at(
            db, [(span.check.id, span.last_failed_at) for span in listed]
        )
        return WhatHappened(
            since=since,
            outage_count=len(spans),
            checks_affected=len(by_check),
            counted_all=len(runs) < _MAX_RUNS and told <= _MAX_RUNS,
            outages=[
                InsightCoreService._outage(
                    span,
                    role,
                    current.get(span.check.id),
                    failures.get((span.check.id, span.last_failed_at)),
                    now,
                )
                for span in listed
            ],
            other_notices=others[:_MAX_OTHER_NOTICES],
        )

    @staticmethod
    async def _down_since_before(
        db: AsyncSession, failed: Collection[UUID], now: datetime
    ) -> list[_Span]:
        """The checks down now with no failure in the window: ones that run less often
        than it is long. Each is known by its last failure alone."""
        down, _ = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, status=CheckHealthStatus.DOWN, limit=_MAX_RUNS
        )
        missed = {check.id: check for check, _, _ in down if check.id not in failed}
        current = await CheckResultCoreService.get_current_results_batch(
            db, list(missed)
        )
        return [
            _Span(
                check=missed[check_id],
                started_at=row.timestamp,
                last_failed_at=row.timestamp,
                failures=1,
                began_earlier=True,
                ended_at=None,
                until=None,
            )
            for check_id, row in current.items()
        ]

    @staticmethod
    def _outage(
        span: _Span,
        role: UserRole,
        current: AggregateRow | None,
        failure: AggregateRow | None,
        now: datetime,
    ) -> Outage:
        down = current is not None and not current.success
        up = current is not None and current.success
        if span.until is None and down:
            state = OutageState.ONGOING
        elif span.ended_at is not None or up:
            state = OutageState.OVER
        else:
            state = OutageState.UNKNOWN
        until = now if state == OutageState.ONGOING else None
        until = until or span.ended_at or span.last_failed_at
        return Outage(
            check_id=span.check.id,
            check_name=span.check.display_name,
            check_type=span.check.check_type,
            started_at=span.started_at,
            began_earlier=span.began_earlier,
            ended_at=span.ended_at,
            state=state,
            duration_seconds=max(0, int((until - span.started_at).total_seconds())),
            failed_results=span.failures,
            error=(
                InsightCoreService._error(failure, span.check, role)
                if failure is not None
                else None
            ),
            notices=span.notices,
        )

    @staticmethod
    def _error(run: AggregateRow, check: Check, role: UserRole) -> str | None:
        """The newest failure's error as `role` reads it, cut to a line's length."""
        error: str | None = run.error
        if role == UserRole.VIEWER:
            error = masked_error(
                error,
                run.metrics,
                ran_synthetic=check.ran_synthetic,
                configured=(check.target, check.nameserver),
                error_kind=run.error_kind,
            )
        if error is not None and len(error) > _ERROR_LENGTH:
            return error[:_ERROR_LENGTH] + "..."
        return error

    @staticmethod
    def _notice(entry: NotificationLogEntry, role: UserRole) -> SentNotice:
        shown = shown_log_entry(entry, role)
        return SentNotice(
            sent_at=shown.sent_at,
            alert_name=shown.alert_name,
            provider_name=shown.provider_name,
            status=shown.status,
            headline=shown.message.headline if shown.message else None,
            why_not_sent=(
                None if shown.status == NotificationStatus.SENT else shown.error_message
            ),
        )

    # ── How the fleet is ────────────────────────────────────────────────────

    @staticmethod
    async def fleet_health(db: AsyncSession) -> FleetHealth:
        """What needs a look now: the checks down, flapping, slower than usual or
        silent, and the agents in trouble. Each list names at most `_LISTED`."""
        now = utc_now()
        down_rows, down = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, status=CheckHealthStatus.DOWN, limit=_LISTED
        )
        silent_rows, silent = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, status=CheckHealthStatus.UNKNOWN, limit=_LISTED
        )
        _, up = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, status=CheckHealthStatus.UP, limit=1
        )
        succeeded = await OutageHistoryCRUD.last_successes(
            db, [check.id for check, _, _ in down_rows], now - _LAST_SUCCESS_WITHIN
        )
        flapping = await InsightCoreService._flapping(db, now)
        slow = await InsightCoreService._slow(db, now)
        agents, agent_total = await AgentCoreService.list_agents(db, limit=1_000)
        troubled = [
            AgentInTrouble(
                agent_id=agent.id,
                agent_name=agent.agent_name or agent.hostname,
                last_seen=agent.last_seen,
                problems=problems,
            )
            for agent in agents
            if (problems := InsightCoreService._problems(agent, now))
        ]
        counts = {
            "checks_up": up,
            "checks_down": down,
            "checks_silent": silent,
            "checks_flapping": len(flapping),
            "checks_slow": len(slow),
            "agents": agent_total,
            "agents_in_trouble": len(troubled),
        }
        return FleetHealth(
            server_version=settings.app_version,
            healthy=not (down or silent or flapping or slow or troubled),
            counts=counts,
            down=[
                DownCheck(
                    check_id=check.id,
                    check_name=check.display_name,
                    last_success_at=succeeded.get(check.id),
                )
                for check, _, _ in down_rows
            ],
            flapping=flapping[:_LISTED],
            slow=slow[:_LISTED],
            silent=[
                SilentCheck(
                    check_id=check.id,
                    check_name=check.display_name,
                    agent_name=check.agent.agent_name or check.agent.hostname,
                )
                for check, _, _ in silent_rows
            ],
            agents=troubled[:_LISTED],
        )

    @staticmethod
    async def _enabled(db: AsyncSession, ids: Sequence[UUID]) -> dict[UUID, Check]:
        return {
            check.id: check
            for check in await CheckCoreService.get_checks_by_ids(db, list(ids))
            if check.enabled
        }

    @staticmethod
    async def _flapping(db: AsyncSession, now: datetime) -> list[FlappingCheck]:
        """The checks with `FLAPPING_OUTAGES` outages in `FLAPPING_WINDOW`, the most
        first."""
        counts = {
            check_id: seen
            for check_id, seen in (
                await OutageHistoryCRUD.run_counts(db, now - FLAPPING_WINDOW)
            ).items()
            if seen >= FLAPPING_OUTAGES
        }
        checks = await InsightCoreService._enabled(db, list(counts))
        found = [
            FlappingCheck(
                check_id=check_id,
                check_name=check.display_name,
                outages=counts[check_id],
            )
            for check_id, check in checks.items()
        ]
        return sorted(found, key=lambda each: (-each.outages, each.check_name))

    @staticmethod
    async def _slow(db: AsyncSession, now: datetime) -> list[SlowCheck]:
        """The checks answering slower than usual, the furthest from it first."""
        slower = {
            row.check_id: row
            for row in await OutageHistoryCRUD.response_times(
                db, recent_since=now - _RECENT, usual_since=now - _USUAL
            )
            if row.recent_count >= _ENOUGH_RESULTS
            and row.usual_hours >= _ENOUGH_HOURS
            and row.recent_ms >= row.usual_ms * SLOW_FACTOR
            and row.recent_ms >= row.usual_ms + SLOW_BY_MS
        }
        checks = await InsightCoreService._enabled(db, list(slower))
        found = [
            SlowCheck(
                check_id=check_id,
                check_name=check.display_name,
                recent_ms=round(slower[check_id].recent_ms, 1),
                usual_ms=round(slower[check_id].usual_ms, 1),
            )
            for check_id, check in checks.items()
        ]
        return sorted(found, key=lambda each: each.usual_ms - each.recent_ms)

    @staticmethod
    def _problems(agent: Agent, now: datetime) -> list[str]:
        """Why an agent needs a look; none for one held out on purpose."""
        if agent.approval_status == AgentApprovalStatus.PENDING:
            return ["Waits for approval"]
        if agent.approval_status != AgentApprovalStatus.ACTIVE:
            return []
        problems = []
        if not agent_live(agent, now):
            problems.append("Offline: no heartbeat within its silence threshold")
        if agent.clock_ahead_seconds is not None:
            fast = f"Clock {shown_minutes(agent.clock_ahead_seconds)} min fast"
            lost = clock_refusing(agent.clock_ahead_seconds)
            problems.append(f"{fast}: results may be lost" if lost else fast)
        if agent.clock_behind_seconds:
            problems.append(f"Clock {agent.clock_behind_seconds} s slow")
        if future_refusal_recent(agent.last_future_refusal_at):
            problems.append(
                f"{agent.future_refused_count} results lost, stamped ahead of time"
            )
        if agent.dead_letter_count:
            problems.append(
                f"{agent.dead_letter_count} report batches refused for good"
            )
        ours = settings.app_version
        if (
            agent.version
            and agent.version != ours
            and "dev"
            not in (
                agent.version,
                ours,
            )
        ):
            problems.append(f"Runs {agent.version}; the server runs {ours}")
        return problems

    # ── Why an alert would tell ─────────────────────────────────────────────

    @staticmethod
    async def explain_alerts(
        db: AsyncSession, role: UserRole, check_id: UUID
    ) -> ExplainedAlerts:
        """Each alert that covers the check, what holds its notifications back now,
        who it would tell, and how its last one went."""
        check = await CheckCoreService.get_check_by_id(db, check_id)
        asked = [check_id, *filter(None, [check.depends_on_check_id])]
        current = await CheckResultCoreService.get_current_results_batch(db, asked)
        result = current.get(check_id)
        held_for_all = await InsightCoreService._held_for_every_alert(
            db, check, current
        )
        mappings = {
            mapping.alert_id: mapping
            for mapping in await AlertCRUD.list_check_mappings(db, check_id)
        }
        alerts, _ = await AlertCRUD.list_paginated(db, limit=_MAX_ALERTS)
        explained: list[ExplainedAlert] = []
        not_covering: list[str] = []
        for alert in alerts:
            mapping = mappings.get(alert.id)
            if mapping is None and not alert.is_global:
                continue
            if mapping is not None and not mapping.is_enabled:
                not_covering.append(f"{alert.name}: switched off for this check")
            elif alert.is_global and not AlertCoverageCoreService.matches(
                AlertCoverageCoreService.filters(alert.trigger_config), check
            ):
                not_covering.append(f"{alert.name}: its filters leave this check out")
            else:
                explained.append(
                    await InsightCoreService._explain(
                        db, role, alert, check_id, mapping, held_for_all
                    )
                )
        if result is None:
            status = CheckHealthStatus.UNKNOWN
        else:
            status = CheckHealthStatus.UP if result.success else CheckHealthStatus.DOWN
        return ExplainedAlerts(
            check_id=check_id,
            check_name=check.display_name,
            status=status,
            would_tell=any(each.would_tell for each in explained),
            alerts=explained,
            not_covering=not_covering,
        )

    @staticmethod
    async def _held_for_every_alert(
        db: AsyncSession, check: Check, current: dict[UUID, AggregateRow]
    ) -> list[str]:
        """What of the check itself keeps every alert from telling of it."""
        held = []
        if not check.enabled:
            held.append("The check is disabled")
        runners = await InsightCoreService._runners(db, check)
        if not runners:
            held.append("No active agent runs the check")
        elif not any(agent_live(agent, utc_now()) for agent in runners):
            held.append("Every agent that runs the check is offline")
        parent_id = check.depends_on_check_id
        if parent_id is not None:
            parent = await CheckCoreService.get_check_by_id(db, parent_id)
            result = current.get(parent_id)
            if parent.enabled and result is not None and not result.success:
                held.append(f"The check it depends on, {parent.display_name}, is down")
        return held

    @staticmethod
    async def _runners(db: AsyncSession, check: Check) -> list[Agent]:
        """The active agents that run the check now."""
        if check.assignment_mode == AssignmentMode.MANUAL:
            owner = check.agent
            active = owner.approval_status == AgentApprovalStatus.ACTIVE
            return [owner] if active else []
        running = set(await AgentAssignmentCoreService.agents_running(db, check))
        return [
            agent
            for agent in await AgentCRUD.list_active_unloaded(db)
            if agent.id in running
        ]

    @staticmethod
    async def _explain(
        db: AsyncSession,
        role: UserRole,
        alert: Alert,
        check_id: UUID,
        mapping: AlertCheckMapping | None,
        held_for_all: Sequence[str],
    ) -> ExplainedAlert:
        now = utc_now()
        held = list(held_for_all)
        if not alert.is_enabled:
            held.append("The alert is off")
        if alert.trigger_type is None:
            held.append("This release does not know its trigger")
        elif alert.trigger_type not in _OUTAGE_TRIGGERS:
            held.append(
                f"No outage triggers it: it tells of {_TELLS_OF[alert.trigger_type]}"
            )
        if mapping and mapping.snoozed_until and mapping.snoozed_until > now:
            held.append(
                f"Snoozed for this check until {mapping.snoozed_until.isoformat()}"
            )
        held_since = (await AlertCoverageCRUD.held_checks(db, alert.id)).get(check_id)
        if held_since is not None:
            held.append(
                "The outage it was already in when the alert came to cover it is not told"
            )
        providers = await InsightCoreService._providers(db, alert.id, now)
        if not providers:
            held.append("It sends through no provider")
        last = await AlertCRUD.get_last_notification_for_dedup(db, alert.id, check_id)
        entry = (
            await NotificationLogCoreService.get_log_by_id(db, last.id)
            if last is not None
            else None
        )
        return ExplainedAlert(
            alert_id=alert.id,
            alert_name=alert.name,
            trigger_type=alert.trigger_type,
            is_global=alert.is_global,
            would_tell=not held and any(p.held_by is None for p in providers),
            held_by=held,
            providers=providers,
            last_notice=InsightCoreService._notice(entry, role) if entry else None,
        )

    @staticmethod
    async def _providers(
        db: AsyncSession, alert_id: UUID, now: datetime
    ) -> list[NotifiedProvider]:
        """Who the alert sends through, each with why it would be sent nothing now."""
        found = []
        for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
            db, alert_id
        ):
            provider = mapping.notification_provider
            if provider.is_enabled:
                # No row is being judged, so none is left out of the count.
                _, held_by = await NotificationCoreService.check_rate_limit(
                    db, provider, now=now, log_id=uuid4()
                )
            else:
                held_by = "The provider is off"
            found.append(
                NotifiedProvider(
                    provider_id=provider.id,
                    provider_name=provider.friendly_name,
                    provider_type=provider.provider_type,
                    held_by=held_by,
                )
            )
        return found
