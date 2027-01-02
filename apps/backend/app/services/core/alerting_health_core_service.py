"""
Alerting health - whether anybody would be told, and what is wrong with LuxSwirl itself.

One reading for the Alerting page, the admin API and MCP. What is wrong it takes from
`PlatformHealthCoreService` and the problems the watch pass keeps, as the
platform_health alert and `fleet_health` do, so none of them says all is well while
another does not. It also offers the alerts an install lacks (`core/starter_alerts.py`),
which nobody is given unasked.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException
from app.core.liveness import agent_live, stopped_at
from app.core.starter_alerts import STARTERS, missing_among
from app.core.telemetry import spanned
from app.crud.alert_crud import AlertCRUD
from app.crud.alerting_health_crud import AlertingHealthCRUD
from app.crud.monitoring_crud import MonitoringCRUD
from app.crud.notification_provider_crud import NotificationProviderCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.enum_model import (
    AlertTriggerType,
    MaintenanceWindowState,
    PlatformProblemKind,
    StarterAlert,
    UserRole,
)
from app.models.platform_problem_model import PlatformProblem
from app.schemas.alert_trigger_config_schema import normalized_trigger_config
from app.schemas.alerting_health_schema import (
    COUNTED_DAYS,
    MAX_NAMED,
    MAX_NOISIEST,
    ActiveSnooze,
    AlertingHealth,
    Choices,
    NamedAlert,
    NoisyCheck,
    OpenWindow,
    ProviderHealth,
    StarterAlertsCreate,
    StarterAlertsMade,
    StarterOffer,
)
from app.schemas.maintenance_cover_schema import maintenance_reason
from app.schemas.platform_health_schema import Finding, PlatformProblemShown
from app.schemas.server_watch_schema import WatchingAgent, read_server_watch
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alerting_choice_core_service import (
    AlertingChoiceCoreService,
    no_alert_for,
)
from app.services.core.alive_call_core_service import AliveCallCoreService
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.summary_report_core_service import SummaryReportCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alerting_health")

_WORKS_AT_ONCE = (PlatformProblemKind.PROVIDER_FAILING, PlatformProblemKind.JOB_FAILING)
# The most providers read: more than any install has.
_PROVIDERS_READ = 200


def _named(alert: Alert) -> NamedAlert:
    return NamedAlert(
        alert_id=alert.id,
        alert_name=alert.name,
        is_platform=alert.trigger_type == AlertTriggerType.PLATFORM_HEALTH,
    )


def _shown(problem: PlatformProblem) -> PlatformProblemShown:
    return PlatformProblemShown(
        id=problem.id,
        kind=problem.kind,
        subject=problem.subject_name,
        subject_id=problem.subject_id,
        detail=problem.detail,
        began_at=problem.began_at,
        ended_at=problem.ended_at,
        snoozed_until=problem.snoozed_until,
        held_by=maintenance_reason(problem.held_by) if problem.held_by else None,
    )


def _just_begun(finding: Finding, now: datetime) -> PlatformProblemShown:
    """One the next pass of the watch will write."""
    return PlatformProblemShown(
        kind=finding.kind,
        subject=finding.subject_name,
        subject_id=finding.subject_id,
        detail=finding.detail,
        began_at=finding.since or now,
    )


class AlertingHealthCoreService:
    """Reads whether alerting works, and makes what an install lacks of it."""

    # ── LuxSwirl's own problems ──────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def problems(db: AsyncSession, now: datetime) -> list[PlatformProblemShown]:
        """What is wrong with LuxSwirl itself now: the problems the watch opened that
        still go on, and those begun since its last pass that need no waiting for (all
        of them, when it is the watch that is dead)."""
        findings = await PlatformHealthCoreService.findings(db, now)
        opened = [
            problem
            for problem in await PlatformProblemCRUD.going_on(db)
            if problem.opened_at is not None
        ]
        known = {(problem.kind, problem.subject_key) for problem in opened}
        found = {finding.key for finding in findings}
        shown = [
            _shown(problem)
            for problem in opened
            # A provider or a job that works again does at once, however long the watch
            # waits to call it over.
            if (problem.kind, problem.subject_key) in found
            or problem.kind not in _WORKS_AT_ONCE
        ]
        shown += [
            _just_begun(finding, now)
            for finding in PlatformHealthCoreService.begun(findings)
            if finding.key not in known
        ]
        return shown

    @staticmethod
    @spanned()
    async def past_problems(
        db: AsyncSession, since: datetime
    ) -> list[PlatformProblemShown]:
        """The problems that went on at `since` or after: those not over, then the last
        over first."""
        going_on = [
            _shown(problem)
            for problem in await PlatformProblemCRUD.going_on(db)
            if problem.opened_at is not None
        ]
        over = await PlatformProblemCRUD.ended_since(db, since, limit=MAX_NAMED)
        return (going_on + [_shown(problem) for problem in over])[:MAX_NAMED]

    @staticmethod
    @spanned()
    async def snooze(
        db: AsyncSession, problem_id: UUID, minutes: int | None, username: str
    ) -> PlatformProblemShown:
        """Tell nobody of a problem for `minutes` from now, or, with None, tell again.

        Raises:
            NotFoundException: There is none with the id that goes on.
        """
        until = utc_now() + timedelta(minutes=minutes) if minutes else None
        problem = await PlatformProblemCRUD.snooze(db, problem_id, until)
        if problem is None:
            raise NotFoundException(f"No problem {problem_id} goes on")
        logger.info(
            "Platform problem snoozed" if minutes else "Platform problem unsnoozed",
            extra={"username": username, "platform_problem_id": str(problem_id)},
        )
        return _shown(problem)

    # ── The reading ──────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def read(db: AsyncSession, role: UserRole | None) -> AlertingHealth:
        """Whether alerting works. The database's size is an admin's to read, as the
        page that says more of it is."""
        now = utc_now()
        since = now - timedelta(days=COUNTED_DAYS)
        alerts = await AlertingHealthCRUD.alerts(db)
        telling = await AlertingHealthCRUD.telling_alert_ids(db)
        providers = await AlertingHealthCoreService._providers(db)
        problems = await AlertingHealthCoreService.problems(db, now)
        coverage = await AlertingChoiceCoreService.coverage(db, alerts, telling)
        silent = [
            _named(alert)
            for alert in alerts
            if alert.is_enabled and alert.id not in telling
        ]
        missing = missing_among({alert.trigger_type for alert in alerts})
        choices = await AlertingChoiceCoreService.choices(
            db, coverage.uncovered, missing
        )
        windows = await MaintenanceWindowCoreService.list_windows(
            db, page=1, per_page=MAX_NAMED, state=MaintenanceWindowState.OPEN
        )
        watch = await AliveCallCoreService.state(db)
        agents = await PlatformProblemCRUD.active_agents(db)
        needs = AlertingHealthCoreService._needs_a_look(
            providers, problems, silent, choices
        )
        # No alert is one: a report that fails keeps nobody from being told.
        needs += await SummaryReportCoreService.troubles(db)
        if watch.held_back:
            needs.append(f"The outside watch is not called: {watch.held_back}")
        elif watch.is_enabled and watch.last_error:
            needs.append(
                f"The last call to the outside watch failed: {watch.last_error}"
            )
        watching = AlertingHealthCoreService._watching(agents, now)
        needs += AlertingHealthCoreService._watch_troubles(watching)
        return AlertingHealth(
            in_order=not needs,
            needs_a_look=needs,
            providers=providers,
            problems=problems[:MAX_NAMED],
            uncovered_count=len(coverage.uncovered),
            uncovered=coverage.uncovered[:MAX_NAMED],
            left_out_count=len(coverage.left_out),
            left_out=coverage.left_out[:MAX_NAMED],
            missing_alerts=missing,
            can_be_accepted=choices.open,
            accepted=choices.accepted,
            alerts_off=[_named(alert) for alert in alerts if not alert.is_enabled][
                :MAX_NAMED
            ],
            alerts_without_provider=silent[:MAX_NAMED],
            snoozes=[
                ActiveSnooze(
                    alert_id=snooze.alert_id,
                    alert_name=snooze.alert_name,
                    check_id=snooze.check_id,
                    check_name=snooze.check_name,
                    snoozed_until=snooze.until,
                )
                for snooze in await AlertingHealthCRUD.snoozes(
                    db, now=now, limit=MAX_NAMED
                )
            ],
            windows=[
                OpenWindow(
                    window_id=window.id,
                    name=window.name,
                    closes_at=window.closes_at,
                    checks=window.covers_now.checks,
                )
                for window in windows.items
            ],
            last_days=await AlertingHealthCRUD.counts_since(db, since),
            noisiest=[
                NoisyCheck(check_id=check_id, check_name=name, notifications=count)
                for check_id, name, count in await AlertingHealthCRUD.noisiest(
                    db, since, limit=MAX_NOISIEST
                )
            ],
            outside_watch=watch,
            watching_agents=watching,
            agents=len(agents),
            agents_live=sum(agent_live(agent, now) for agent in agents),
            database_size_bytes=(
                await MonitoringCRUD.get_database_size_bytes(db)
                if role == UserRole.ADMIN
                else None
            ),
        )

    @staticmethod
    def _watching(agents: Sequence[Agent], now: datetime) -> list[WatchingAgent]:
        """The agents that watch this server, by name."""
        return [
            WatchingAgent(
                agent_id=agent.id,
                agent_name=agent.agent_name,
                is_online=agent_live(agent, now) and stopped_at(agent) is None,
                last_seen=agent.last_seen,
                watch=watch,
            )
            for agent in agents
            if (watch := read_server_watch(agent.server_watch)) is not None
        ][:MAX_NAMED]

    @staticmethod
    def _watch_troubles(watching: Sequence[WatchingAgent]) -> list[str]:
        """What keeps an agent that watches this server from telling of it."""
        troubles = [
            f"The agent {each.agent_name} watches LuxSwirl, and its last {way.way} "
            f"message was not sent: {way.error}"
            for each in watching
            for way in each.watch.ways
            if way.error
        ]
        if watching and not any(each.is_online for each in watching):
            names = ", ".join(str(each.agent_name) for each in watching)
            troubles.append(f"No agent that watches LuxSwirl is online: {names}")
        return troubles

    @staticmethod
    @spanned()
    async def _providers(db: AsyncSession) -> list[ProviderHealth]:
        rows, _ = await NotificationProviderCRUD.list_paginated(
            db, limit=_PROVIDERS_READ
        )
        shown = []
        for provider in sorted(rows, key=lambda each: each.friendly_name.lower()):
            sends = await PlatformHealthCoreService.sends_of(db, provider)
            shown.append(
                ProviderHealth(
                    provider_id=provider.id,
                    provider_name=provider.friendly_name,
                    is_enabled=provider.is_enabled,
                    last_received_at=await PlatformProblemCRUD.last_received_at(
                        db, provider.id
                    ),
                    last_test_at=provider.last_test_at,
                    last_test_error=sends.test_error,
                    failing=sends.told() if sends.failing else None,
                    failing_since=sends.failing_since,
                )
            )
        return shown

    @staticmethod
    def _needs_a_look(
        providers: Sequence[ProviderHealth],
        problems: Sequence[PlatformProblemShown],
        silent: Sequence[NamedAlert],
        choices: Choices,
    ) -> list[str]:
        """What a person should see to, the worst first."""
        needs = []
        if not any(provider.is_enabled for provider in providers):
            needs.append("No notification provider is on: nobody is told of anything")
        needs += [f"{problem.subject}: {problem.detail}" for problem in problems]
        needs += [
            f"{provider.provider_name}: its last test failed: {provider.last_test_error}"
            for provider in providers
            if provider.is_enabled and provider.last_test_error and not provider.failing
        ]
        needs += [
            f"The alert {alert.alert_name} has no provider that is on, and tells nobody"
            for alert in silent
        ]
        needs += [found.says for found in choices.open if found.checks]
        if choices.missing:
            needs.append(no_alert_for(choices.missing))
        return needs

    # ── The alerts an install should have ────────────────────────────────────

    @staticmethod
    @spanned()
    async def missing(db: AsyncSession) -> list[StarterAlert]:
        """The starter alerts there is none of."""
        return missing_among(await AlertingHealthCRUD.triggers(db))

    @staticmethod
    @spanned()
    async def offered(db: AsyncSession) -> list[StarterOffer]:
        """The starter alerts there is none of, as a form offers them."""
        missing = await AlertingHealthCoreService.missing(db)
        choices = await AlertingChoiceCoreService.choices(db, (), missing)
        return [
            StarterOffer(
                value=kind,
                name=STARTERS[kind].name,
                description=STARTERS[kind].description,
                accepted=kind not in choices.missing,
            )
            for kind in missing
        ]

    @staticmethod
    @spanned()
    async def add_starters(
        db: AsyncSession, data: StarterAlertsCreate
    ) -> StarterAlertsMade:
        """Make the alerts asked for that there is none of, sent through these
        providers. Asking twice makes them once. One accepted as missing is made only
        when it is named.

        Raises:
            ValidationException: A provider id names none.
        """
        provider_ids = list(dict.fromkeys(data.notification_provider_ids))
        await AlertCoreService.require_providers(db, provider_ids)
        await AlertingHealthCRUD.hold_starters(db)
        lacking = await AlertingHealthCoreService.missing(db)
        choices = await AlertingChoiceCoreService.choices(db, (), lacking)
        asked = data.alerts or [
            kind
            for kind in StarterAlert
            if kind not in lacking or kind in choices.missing
        ]
        made = []
        for kind in StarterAlert:
            if kind not in asked or kind not in lacking:
                continue
            starter = STARTERS[kind]
            alert = await AlertCRUD.add_alert(
                db,
                Alert(
                    name=starter.name,
                    description=starter.description,
                    trigger_type=starter.trigger_type,
                    trigger_config=normalized_trigger_config(
                        starter.trigger_type, dict(starter.trigger_config)
                    ),
                    is_enabled=True,
                    is_global=starter.trigger_type != AlertTriggerType.PLATFORM_HEALTH,
                    notify_on_recovery=True,
                    resend_interval_minutes=starter.resend_interval_minutes,
                ),
                provider_ids=provider_ids,
                check_ids=(),
            )
            made.append(_named(alert))
        logger.info(
            "Starter alerts made",
            extra={"alerts": [alert.alert_name for alert in made]},
        )
        return StarterAlertsMade(
            made=made, had=[kind for kind in asked if kind not in lacking]
        )
