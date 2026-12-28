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

from app.core.agent_processes import far_over
from app.core.alert_state import (
    AGENT_OFFLINE,
    AGENT_ONLINE,
    OUTAGE_TRIGGERS,
    shown_as,
    told_before,
)
from app.core.clock_lead import clock_refusing, future_refusal_recent, shown_minutes
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live, silent_after, stopped_at
from app.core.outage_span import OutageSpan, going_on_before, outage_spans
from app.core.target_origin import masked_error
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.outage_history_crud import (
    MAX_PIECES,
    AggregateRow,
    OutageHistoryCRUD,
)
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import (
    AgentApprovalStatus,
    AlertTriggerType,
    AssignmentMode,
    CheckHealthStatus,
    CheckType,
    NotificationStatus,
    OutageState,
    PlatformProblemKind,
    UserRole,
)
from app.schemas.alert_trigger_config_schema import tells_of_a_failure
from app.schemas.insight_schema import (
    LAST_SUCCESS_DAYS,
    MAX_NOTICES,
    MAX_OTHER_NOTICES,
    AgentInTrouble,
    DegradedCheck,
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
from app.schemas.maintenance_cover_schema import (
    Cover,
    HeldByWindow,
    maintenance_reason,
)
from app.schemas.notification_log_schema import NotificationLogEntry, NotificationNews
from app.schemas.platform_health_schema import AGENT_KINDS, PlatformProblemShown
from app.services.core.admin_notification_core_service import shown_log_entry
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alerting_health_core_service import (
    AlertingHealthCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.notification_log_core_service import NotificationLogCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService

# The most runs of failures, and notifications, one answer is made from.
_MAX_RUNS = 5_000
_MAX_NEWS = 5_000
# How long before the window the start of an outage already going on is looked for.
_START_WITHIN = timedelta(days=7)
# The same for a check that stores a result less than once a day: it has few.
_SLOW_START_WITHIN = timedelta(days=365)
_DAY_SECONDS = 86_400
# How far back the notifications of one that began before that are read.
_OLDEST_NEWS = timedelta(days=365)
# The most reads that look for the last time their checks were up.
_UP_READS = 5
# How far the server's clock and an agent's may be apart.
_CLOCKS_APART = timedelta(minutes=5)
# The most checks or agents each list of the fleet's health names.
_LISTED = 100
# The most alerts judged against one check.
_MAX_ALERTS = 1_000

# What an alert no outage triggers tells of.
_TELLS_OF = {
    AlertTriggerType.THRESHOLD: "slow answers",
    AlertTriggerType.SSL_CERT_EXPIRY: "a certificate near its expiry",
    AlertTriggerType.NO_DATA: "a check that stopped reporting",
    AlertTriggerType.AGENT_OFFLINE: "an agent gone silent",
}

# The states a row about an agent, not a check, records.
_AGENT_STATES = {AGENT_OFFLINE, AGENT_ONLINE, told_before(AGENT_OFFLINE)}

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
_LAST_SUCCESS_WITHIN = timedelta(days=LAST_SUCCESS_DAYS)

# The longest error or headline an answer quotes: the result, or the log, holds the
# whole of it.
_TEXT_LENGTH = 300


def _shortened(text: str) -> str:
    """`text` cut to what an answer quotes."""
    return text if len(text) <= _TEXT_LENGTH else text[:_TEXT_LENGTH] + "..."


def _cut(text: str | None) -> str | None:
    return None if text is None else _shortened(text)


def _subject_line(entry: NotificationLogEntry) -> str:
    """What a notification with no message kept was about, and the status it had."""
    kind = "agent" if entry.notification_hash in _AGENT_STATES else "check"
    if entry.platform_subject:
        over = "is over" if entry.success else "goes on"
        return f"{entry.platform_subject}: the problem {over}"
    subject = entry.display_name or entry.agent_name
    status = shown_as(entry.notification_hash, entry.success)
    if status is None:
        return f"About {subject or f'a deleted {kind}'}"
    return f"{subject or f'A deleted {kind}'} is {status}"


@dataclass
class _Outage:
    """An outage, and the notifications about it."""

    span: OutageSpan
    news: list[NotificationNews] = field(default_factory=list)

    def shown_news(self) -> list[NotificationNews]:
        """The ones an answer lists, newest first: the first ever, which says when
        somebody was told, and the newest."""
        if len(self.news) <= MAX_NOTICES:
            return self.news
        return [*self.news[: MAX_NOTICES - 1], self.news[-1]]


def _decided_on(news: NotificationNews) -> datetime:
    """When the result a notification was decided on was taken."""
    return news.check_result_timestamp or news.sent_at


def _told_of(outages: Sequence[_Outage], news: NotificationNews) -> _Outage | None:
    """Which of a check's outages, newest first, a notification is about: the last one
    begun by the result it was decided on, whenever that reached the server."""
    decided_on = _decided_on(news)
    return next((each for each in outages if each.span.started_at <= decided_on), None)


def _named_or_not(
    problem: PlatformProblemShown, *, notifications: bool = True, agents: bool = True
) -> PlatformProblemShown:
    """The problem as a token reads it: one that may not read of providers, or of
    agents, learns that one is in trouble, and not which or why."""
    if problem.kind == PlatformProblemKind.PROVIDER_FAILING and not notifications:
        subject, detail = "A notification provider", "Its last sends failed"
    elif problem.kind in AGENT_KINDS and not agents:
        subject, detail = "An agent", "Is in trouble"
    else:
        return problem
    return problem.model_copy(
        update={"subject": subject, "subject_id": None, "detail": detail}
    )


class InsightCoreService:
    """Reads what happened, how the fleet is, and why an alert would tell."""

    # ── What happened ───────────────────────────────────────────────────────

    @staticmethod
    async def _spans(
        db: AsyncSession, since: datetime, now: datetime
    ) -> tuple[dict[UUID, list[OutageSpan]], bool]:
        """Each check's outages since `since`, newest first, and whether they are all."""
        runs, whole = await OutageHistoryCRUD.failure_runs(db, since, limit=_MAX_RUNS)
        ids = list({run.check_id for run in runs})
        checks = {
            check.id: check
            for check in await CheckCoreService.get_checks_by_ids(db, ids)
        }
        return outage_spans(runs, checks, now), whole

    @staticmethod
    async def what_happened(
        db: AsyncSession,
        role: UserRole,
        hours: int,
        *,
        limit: int,
        reads_agents: bool = True,
    ) -> WhatHappened:
        """The outages of the last `hours`, those going on first and then the newest,
        `limit` of them listed, and what alerts sent about each and besides."""
        now = utc_now()
        since = now - timedelta(hours=hours)
        spans, whole = await InsightCoreService._spans(db, since, now)
        spans |= await InsightCoreService._down_since_before(db, spans, since, now)
        every = [span for of_check in spans.values() for span in of_check]
        every.sort(key=lambda span: (span.until is None, span.started_at), reverse=True)
        listed = every[:limit]
        older = await InsightCoreService._find_starts(db, listed, since)
        by_check = {
            check_id: [_Outage(span) for span in of_check]
            for check_id, of_check in spans.items()
        }
        ids = list({span.check.id for span in listed})

        # Read from where the oldest listed outage began, for its checks alone, so that
        # a flood about another check hides none of it.
        about = await NotificationLogCoreService.outage_news(
            db,
            min([since, *(span.started_at for span in listed)]) - _CLOCKS_APART,
            check_ids=ids,
            limit=_MAX_NEWS,
        )
        for news in about:
            if (outage := _told_of(by_check[news.check_id], news)) is not None:
                outage.news.append(news)
        outages = {
            id(each.span): each for of_check in by_check.values() for each in of_check
        }
        told_before = await InsightCoreService._tell_older(
            db, [outages[id(span)] for span in older], now
        )
        recent = await NotificationLogCoreService.outage_news(
            db, since, limit=_MAX_NEWS
        )
        unmatched = [
            news.id
            for news in recent
            if _told_of(by_check.get(news.check_id, []), news) is None
        ][:MAX_OTHER_NOTICES]

        shown = [outages[id(span)] for span in listed]
        notices = await InsightCoreService._notices(
            db,
            role,
            [*unmatched, *(news.id for each in shown for news in each.shown_news())],
        )
        besides, _ = await NotificationLogCoreService.get_logs_paginated(
            db, since=since, about_outages=False, limit=MAX_OTHER_NOTICES
        )
        others = [InsightCoreService._notice(entry, role) for entry in besides]
        others += [notices[log_id] for log_id in unmatched if log_id in notices]
        others.sort(key=lambda notice: notice.sent_at, reverse=True)

        holds = await MaintenanceHoldCoreService.held_since(
            db, min([since, *(span.started_at for span in listed)])
        )
        current = await CheckResultCoreService.get_current_results_batch(db, ids)
        failures = await OutageHistoryCRUD.results_at(
            db, [(span.check.id, span.last_failed_at) for span in listed]
        )
        return WhatHappened(
            since=since,
            outage_count=len(every),
            checks_affected=len(spans),
            counted_all=whole and max(len(about), len(recent), told_before) < _MAX_NEWS,
            outages=[
                InsightCoreService._outage(
                    each,
                    role,
                    notices,
                    current.get(each.span.check.id),
                    failures.get((each.span.check.id, each.span.last_failed_at)),
                    now,
                    InsightCoreService._held_by(each.span, holds),
                )
                for each in shown
            ],
            other_notices=others[:MAX_OTHER_NOTICES],
            held=await MaintenanceHoldCoreService.described(
                db,
                [
                    each
                    for each in holds
                    if each.hold.ended_at is None or each.hold.ended_at >= since
                ][:MAX_OTHER_NOTICES],
            ),
            platform_problems=[
                _named_or_not(problem, agents=reads_agents)
                for problem in await AlertingHealthCoreService.past_problems(db, since)
            ],
        )

    @staticmethod
    def _held_by(span: OutageSpan, holds: Sequence[HeldByWindow]) -> list[str]:
        """The maintenance windows that held a notification about an outage: while
        it lasted, or its end."""
        ended = span.ended_at or span.until
        return list(
            dict.fromkeys(
                maintenance_reason(each.hold.window_name)
                for each in holds
                if each.hold.check_id == span.check.id
                and each.trigger_type in OUTAGE_TRIGGERS
                and (ended is None or each.hold.since <= ended)
                and (
                    each.hold.ended_at is None or each.hold.ended_at >= span.started_at
                )
            )
        )

    @staticmethod
    async def _down_since_before(
        db: AsyncSession,
        spans: Mapping[UUID, list[OutageSpan]],
        since: datetime,
        now: datetime,
    ) -> dict[UUID, list[OutageSpan]]:
        """The outages, `spans` taken in, of the checks down now by a failure from before
        the window: ones that run less often than it is long. Each is known by its last
        failure alone. Of a replicate check, any of its agents may be the one."""
        down, _ = await CheckCoreService.list_checks_with_health(
            db,
            enabled_only=True,
            status=CheckHealthStatus.DOWN,
            with_heartbeats=True,
            limit=_MAX_RUNS,
        )
        checks = {check.id: check for check, _, _, _ in down}
        replicated = {
            check.id
            for check in checks.values()
            if check.assignment_mode == AssignmentMode.REPLICATE
        }
        current = await CheckResultCoreService.get_current_results_batch(
            db, [each for each in checks if each not in replicated | spans.keys()]
        )
        failing: list[tuple[UUID, UUID | None, datetime]] = [
            (check_id, None, row.timestamp) for check_id, row in current.items()
        ]
        if replicated:
            placement = await AgentAssignmentCoreService.placement(db, replicated)
            failing += [
                (check_id, agent_id, failed_at)
                for check_id, agent_id, failed_at in await OutageHistoryCRUD.left_failing(
                    db,
                    [
                        (check_id, agent_id, now - silent_after(interval))
                        for check_id, agents in placement.items()
                        for interval in [checks[check_id].interval_seconds]
                        for agent_id in agents
                    ],
                )
                if failed_at < since or check_id not in spans
            ]
        found: dict[UUID, list[OutageSpan]] = {}
        for check_id, agent_id, failed_at in failing:
            found[check_id] = going_on_before(
                checks[check_id],
                agent_id,
                failed_at,
                found.get(check_id) or spans.get(check_id, []),
            )
        return found

    @staticmethod
    async def _find_starts(
        db: AsyncSession, listed: Sequence[OutageSpan], since: datetime
    ) -> list[OutageSpan]:
        """Date each listed outage that was already going on from its first failure, the
        earliest of its agents'. The ones found to begin before that is looked for."""
        asked = [
            (span, agent_id, failed_at)
            for span in listed
            for agent_id, failed_at in span.earlier
        ]
        older: dict[int, OutageSpan] = {}
        for within, slow in ((_START_WITHIN, False), (_SLOW_START_WITHIN, True)):
            some = [
                each
                for each in asked
                if ((each[0].check.interval_seconds or 0) > _DAY_SECONDS) is slow
            ]
            starts = await OutageHistoryCRUD.first_failures(
                db,
                [
                    (span.check.id, agent_id, failed_at)
                    for span, agent_id, failed_at in some
                ],
                since - within,
            )
            for (span, _, _), (began, found) in zip(some, starts, strict=True):
                span.started_at = min(span.started_at, began)
                if not found:
                    older[id(span)] = span
        return list(older.values())

    @staticmethod
    async def _tell_older(
        db: AsyncSession, older: Sequence[_Outage], now: datetime
    ) -> int:
        """Add to each outage that began before its start was looked for what alerts
        decided about it before then: back to the last time the check was up, as a
        result or one of them says. It is dated from the oldest of them, a failure too.
        How many were read."""
        if not older:
            return 0
        read = await NotificationLogCoreService.outage_news(
            db,
            now - _OLDEST_NEWS,
            check_ids=[each.span.check.id for each in older],
            limit=_MAX_NEWS,
        )
        before = [
            [
                news
                for news in read
                if news.check_id == each.span.check.id
                and _decided_on(news) < each.span.started_at
            ]
            for each in older
        ]
        ups = await InsightCoreService._last_up(
            db,
            {
                place: (older[place].span, min(map(_decided_on, news)))
                for place, news in enumerate(before)
                if news
            },
        )
        for place, outage in enumerate(older):
            up = ups.get(place)
            for news in before[place]:
                if news.recovery:
                    if up is None:
                        break
                    # Another agent's outage ended, within this one.
                    continue
                decided_on = _decided_on(news)
                if up is not None and decided_on <= up:
                    continue
                outage.news.append(news)
                outage.span.started_at = min(outage.span.started_at, decided_on)
        return len(read)

    @staticmethod
    async def _last_up(
        db: AsyncSession, asked: Mapping[int, tuple[OutageSpan, datetime]]
    ) -> dict[int, datetime | None]:
        """When the check of each outage was last up before the start known, looked for
        back to the time given with it: of a replicate check's failing agents, the one
        that was up longest ago. One that never was, was not down before it registered.
        None where no result says, as after `_UP_READS` reads."""
        found: dict[int, list[datetime | None]] = defaultdict(list)
        left = [
            (place, span.check.id, agent_id, since, span.started_at)
            for place, (span, since) in asked.items()
            for agent_id, _ in span.earlier
        ]
        for _ in range(_UP_READS):
            if not left:
                break
            most = max(1, MAX_PIECES // len(left))
            rows = await OutageHistoryCRUD.before_failures(
                db, [each[1:] for each in left], most=most
            )
            further = []
            for (place, check_id, agent_id, since, before), row in zip(
                left, rows, strict=True
            ):
                if row.up_at is not None:
                    found[place].append(row.up_at)
                elif row.results == most:
                    further.append((place, check_id, agent_id, since, row.oldest_at))
                elif row.first_seen is not None:
                    began = min(row.first_seen, row.oldest_at or before)
                    found[place].append(began - timedelta(microseconds=1))
                else:
                    found[place].append(None)
            left = further
        for place, *_ in left:
            found[place].append(None)
        return {
            place: None if None in of_agents else min(up for up in of_agents if up)
            for place, of_agents in found.items()
        }

    @staticmethod
    async def _notices(
        db: AsyncSession, role: UserRole, log_ids: Collection[UUID]
    ) -> dict[UUID, SentNotice]:
        """These notifications as `role` reads them, by id."""
        entries, _ = await NotificationLogCoreService.get_logs_paginated(
            db, ids=log_ids, limit=len(log_ids)
        )
        return {entry.id: InsightCoreService._notice(entry, role) for entry in entries}

    @staticmethod
    def _outage(
        outage: _Outage,
        role: UserRole,
        notices: Mapping[UUID, SentNotice],
        current: AggregateRow | None,
        failure: AggregateRow | None,
        now: datetime,
        held_by: list[str],
    ) -> Outage:
        span = outage.span
        state = span.state(None if current is None else bool(current.success))
        until = now if state == OutageState.ONGOING else span.ended_at
        length = (until or span.last_failed_at) - span.started_at
        return Outage(
            check_id=span.check.id,
            check_name=span.check.display_name,
            check_type=span.check.check_type,
            started_at=span.started_at,
            began_earlier=span.began_earlier,
            ended_at=span.ended_at,
            state=state,
            duration_seconds=max(0, int(length.total_seconds())),
            failed_results=span.failures,
            error=(
                InsightCoreService._error(failure, span.check, role)
                if failure is not None
                else None
            ),
            told=any(
                news.reached or news.status == NotificationStatus.SENT
                for news in outage.news
            ),
            held_by=held_by,
            notice_count=len(outage.news),
            notices=[
                notices[news.id] for news in outage.shown_news() if news.id in notices
            ],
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
        return _cut(error)

    @staticmethod
    def _notice(entry: NotificationLogEntry, role: UserRole) -> SentNotice:
        shown = shown_log_entry(entry, role)
        return SentNotice(
            sent_at=shown.sent_at,
            alert_name=shown.alert_name,
            provider_name=shown.provider_name,
            status=shown.status,
            headline=_shortened(
                shown.message.headline if shown.message else _subject_line(entry)
            ),
            why_not_sent=(
                None if shown.status == NotificationStatus.SENT else shown.error_message
            ),
        )

    # ── How the fleet is ────────────────────────────────────────────────────

    @staticmethod
    async def fleet_health(
        db: AsyncSession, *, reads_notifications: bool = True
    ) -> FleetHealth:
        """What needs a look now: the checks down, flapping, slower than usual or
        silent, the agents in trouble, and what is wrong with LuxSwirl itself. Each list names at most `_LISTED`."""
        now = utc_now()
        down_rows, down = await CheckCoreService.list_checks_with_health(
            db,
            enabled_only=True,
            status=CheckHealthStatus.DOWN,
            with_heartbeats=True,
            limit=_LISTED,
        )
        # A heartbeat with no result yet waits for its first call: it is not silent.
        silent_rows, silent = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, status=CheckHealthStatus.UNKNOWN, limit=_LISTED
        )
        _, up = await CheckCoreService.list_checks_with_health(
            db,
            enabled_only=True,
            status=CheckHealthStatus.UP,
            with_heartbeats=True,
            limit=1,
        )
        degraded_rows, degraded = await CheckCoreService.list_checks_with_health(
            db, enabled_only=True, degraded=True, limit=_LISTED
        )
        succeeded = await OutageHistoryCRUD.last_successes(
            db, [check.id for check, _, _, _ in down_rows], now - _LAST_SUCCESS_WITHIN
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
        platform = [
            _named_or_not(problem, notifications=reads_notifications)
            for problem in await AlertingHealthCoreService.problems(db, now)
        ]
        counts = {
            "checks_up": up,
            "checks_down": down,
            "checks_silent": silent,
            "checks_flapping": len(flapping),
            "checks_slow": len(slow),
            "checks_degraded": degraded,
            "agents": agent_total,
            "agents_in_trouble": len(troubled),
            "platform_problems": len(platform),
        }
        return FleetHealth(
            server_version=settings.app_version,
            healthy=not (
                down or silent or flapping or slow or degraded or troubled or platform
            ),
            counts=counts,
            down=[
                DownCheck(
                    check_id=check.id,
                    check_name=check.display_name,
                    last_success_at=succeeded.get(check.id),
                )
                for check, _, _, _ in down_rows
            ],
            flapping=flapping[:_LISTED],
            slow=slow[:_LISTED],
            degraded=[
                DegradedCheck(
                    check_id=check.id,
                    check_name=check.display_name,
                    latency_ms=slow_ms,
                    latency_warn_ms=check.latency_warn_ms,
                )
                for check, _, _, slow_ms in degraded_rows
                if slow_ms is not None and check.latency_warn_ms is not None
            ],
            silent=[
                SilentCheck(
                    check_id=check.id,
                    check_name=check.display_name,
                    agent_name=check.agent.agent_name or check.agent.hostname,
                )
                for check, _, _, _ in silent_rows
            ],
            agents=troubled[:_LISTED],
            platform_problems=platform[:_LISTED],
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
        spans, _ = await InsightCoreService._spans(db, now - FLAPPING_WINDOW, now)
        found = [
            FlappingCheck(
                check_id=check_id,
                check_name=of_check[0].check.display_name,
                outages=len(of_check),
            )
            for check_id, of_check in spans.items()
            if len(of_check) >= FLAPPING_OUTAGES and of_check[0].check.enabled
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
            problems.append(
                "Offline: no heartbeat within its silence threshold"
                if stopped_at(agent) is None
                else "Offline: it was stopped, and has not started again"
            )
        if agent.clock_ahead_seconds is not None:
            fast = f"Clock {shown_minutes(agent.clock_ahead_seconds)} min fast"
            lost = clock_refusing(agent.clock_ahead_seconds)
            problems.append(f"{fast}: results may be lost" if lost else fast)
        if agent.clock_behind_seconds:
            problems.append(f"Clock {agent.clock_behind_seconds} s slow")
        if far_over(agent.subprocess_count):
            problems.append(
                f"Holds {agent.subprocess_count} processes, far more than its checks "
                "need: at its container's limit none can run"
            )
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
        above = await CheckDependencyCoreService.ancestors(db, check_id)
        asked = [check_id, *(each.id for each in above)]
        current = await CheckResultCoreService.get_current_results_batch(db, asked)
        result = current.get(check_id)
        cover = await MaintenanceCoverCoreService.cover(db, [utc_now()], [check_id])
        held_for_all = await InsightCoreService._held_for_every_alert(
            db, check, above, current, cover
        )
        held_in_part = InsightCoreService._held_in_part(check_id, cover)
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
                        db, role, alert, check_id, mapping, held_for_all, held_in_part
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
    def _held_in_part(check_id: UUID, cover: Cover) -> list[str]:
        """The windows that cover some of the agents that run the check: what those
        find is held, and what the others find is told."""
        now = utc_now()
        away = cover.away(check_id, now)
        if cover.holds_check(check_id, now) is not None or not away:
            return []
        names = {
            held.told()
            for agent_id in away
            if (held := cover.holds_agent(agent_id, now)) is not None
        }
        running = len(cover.runners.get(check_id, ()))
        return [
            f"{name} (on {len(away)} of the {running} agents that run it)"
            for name in sorted(names)
        ]

    @staticmethod
    async def _held_for_every_alert(
        db: AsyncSession,
        check: Check,
        above: Sequence[Check],
        current: dict[UUID, AggregateRow],
        cover: Cover,
    ) -> list[str]:
        """What of the check itself keeps every alert from telling of it."""
        held = []
        if not check.enabled:
            held.append("The check is disabled")
        now = utc_now()
        if (by_window := cover.holds_check(check.id, now)) is not None:
            held.append(by_window.told())
        if check.check_type == CheckType.HEARTBEAT:
            return held
        runners = await InsightCoreService._runners(db, check)
        if not runners:
            held.append("No active agent runs the check")
        elif not any(agent_live(agent, utc_now()) for agent in runners):
            held.append("Every agent that runs the check is offline")
        for each in above:
            result = current.get(each.id)
            if result is None or result.success:
                continue
            held.append(
                f"The check it depends on, {each.display_name}, is down"
                if each is above[0]
                else f"{each.display_name}, which it depends on through "
                f"{above[0].display_name}, is down"
            )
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
        held_in_part: Sequence[str],
    ) -> ExplainedAlert:
        now = utc_now()
        held = list(held_for_all)
        if not alert.is_enabled:
            held.append("The alert is off")
        if alert.trigger_type is None:
            held.append("This release does not know its trigger")
        elif alert.trigger_type not in OUTAGE_TRIGGERS:
            held.append(
                f"No outage triggers it: it tells of {_TELLS_OF[alert.trigger_type]}"
            )
        elif not tells_of_a_failure(alert.trigger_config):
            held.append("It is not set to fire on a failure")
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
            held_by=[*held, *held_in_part],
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
            held_by: str | None
            if provider.provider_type is None:
                held_by = "This release does not know its type"
            elif provider.is_enabled:
                # No row is being judged, so none is left out of the count.
                _, held_by = await NotificationCoreService.check_rate_limit(
                    db, provider, now=now, log_id=uuid4()
                )
                sends = await PlatformHealthCoreService.sends_of(db, provider)
                held_by = held_by or sends.trouble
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
