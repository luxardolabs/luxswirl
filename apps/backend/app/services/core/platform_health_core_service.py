"""
Platform health - what is wrong with LuxSwirl itself, read from what it stores.

One reading for everybody who asks: the pass that opens and ends problems
(`PlatformWatchCoreService`), the Alerting page, `fleet_health`, `explain_alerts` and
the alive call. It reads and decides nothing: how long a thing must last, and who is
told, is the pass's.

What it looks at, and why each line is where it is:

- An agent near a limit: from `NEAR_PERCENT` of the processes or open files its
  container may hold, or `MEMORY_NEAR_PERCENT` of its memory, or, whatever the limit,
  far more processes than its checks can need (`core/agent_processes.py`). It is over
  only some way below that, so a figure that hovers at the line is one problem. An
  agent that is offline has no figures: its last ones neither begin a problem nor end
  one.
- An agent losing results: report batches the server refused for good, or results
  refused as stamped ahead of time, within a day.
- An agent's backlog: it is online, and what is on its disk does not get less from its
  oldest on. One that drains after an outage does at every heartbeat; one at its cap
  drops its oldest for each new one, which is no progress.
- A provider that fails: its last sends failed, and nobody received one since, nor did a
  test work.
- A scheduler job that failed several times in a row, was switched off for it, or is
  long overdue.
- TimescaleDB's policies that failed several times in a row, as one problem: they mostly
  fail together, and of one cause.
- Alerting stuck: a queue whose oldest row stays, or a loop of this process that ends no
  pass.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import pass_beats
from app.core.agent_processes import FAR_OVER, far_over
from app.core.alert_state import OUTAGE_TRIGGERS
from app.core.clock_lead import FUTURE_REFUSAL_SHOWN_FOR
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live
from app.core.telemetry import spanned
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.models.agent_model import Agent
from app.models.enum_model import PlatformProblemKind, SchedulerExecutionStatus
from app.models.notification_provider_model import NotificationProvider
from app.models.scheduler_model import JobConfiguration
from app.schemas.alert_trigger_config_schema import tells_of_a_failure
from app.schemas.platform_health_schema import POLICIES_KEY, Finding, ProviderSends
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.timescale_policy_core_service import TimescalePolicyCoreService
from app.shared.credential_mask import mask_url_paths

# Where an agent's figure is near its limit, and where it is well below it again.
NEAR_PERCENT, BELOW_PERCENT = 80, 70
MEMORY_NEAR_PERCENT, MEMORY_BELOW_PERCENT = 90, 80
# A burst of browsers, or a scan, is over sooner.
NEAR_LASTS = timedelta(minutes=5)
# How long results lost are news: as long as the agent's card shows them.
LOST_SHOWN_FOR = FUTURE_REFUSAL_SHOWN_FOR
# How long the oldest batch on an agent's disk stays before it is stuck.
BACKLOG_LASTS = timedelta(minutes=15)
# A notification tried this often has failed for over ten minutes.
TRIED_OFTEN = 3
# How often in a row a job fails before it is no passing trouble.
JOB_FAILURES = 3
JOB_OVERDUE_BY = timedelta(minutes=10)
# How long a queue's oldest row stays, or a loop ends no pass, before alerting is stuck.
STUCK_AFTER = timedelta(minutes=10)

_LOOPS = {
    pass_beats.DECISIONS: "Alert decisions",
    pass_beats.DELIVERIES: "Notification delivery",
}


@dataclass(frozen=True, slots=True)
class _Figure:
    """One of an agent's figures against its limit."""

    text: str
    near: bool
    below: bool


def _against(
    held: float | None, limit: int | None, what: str, near: int, below: int
) -> list[_Figure]:
    """`held` against `limit`; nothing where either is not known."""
    if held is None or not limit:
        return []
    percent = held / limit * 100
    return [
        _Figure(
            f"{held:,.0f} of the {limit:,} {what} ({percent:.0f}%)",
            percent >= near,
            percent < below,
        )
    ]


def _name(agent: Agent) -> str:
    return agent.agent_name or agent.hostname or str(agent.id)


class PlatformHealthCoreService:
    """Reads what is wrong with LuxSwirl itself."""

    @staticmethod
    @spanned()
    async def findings(db: AsyncSession, now: datetime) -> list[Finding]:
        """Everything wrong now, or in between, one a kind and subject."""
        found: list[Finding] = []
        for agent in await PlatformProblemCRUD.active_agents(db):
            found += PlatformHealthCoreService._of_agent(agent, now)
        for provider in await PlatformProblemCRUD.enabled_providers(db):
            sends = await PlatformHealthCoreService.sends_of(db, provider)
            if sends.failing:
                found.append(
                    Finding(
                        PlatformProblemKind.PROVIDER_FAILING,
                        str(provider.id),
                        provider.friendly_name,
                        sends.told(),
                        subject_id=provider.id,
                        since=sends.failing_since,
                    )
                )
        for job in await PlatformProblemCRUD.jobs(db):
            found += PlatformHealthCoreService._of_job(job, now)
        found += await PlatformHealthCoreService._policies(db)
        return found + await PlatformHealthCoreService.stuck(db, now)

    # ── Agents ───────────────────────────────────────────────────────────────

    @staticmethod
    def _of_agent(agent: Agent, now: datetime) -> list[Finding]:
        found = []
        for kind, read in (
            (
                PlatformProblemKind.AGENT_NEAR_LIMIT,
                PlatformHealthCoreService._near_limit,
            ),
            (PlatformProblemKind.AGENT_LOSING_RESULTS, PlatformHealthCoreService._lost),
            (PlatformProblemKind.AGENT_BACKLOG, PlatformHealthCoreService._backlog),
        ):
            finding = read(kind, agent, now)
            if finding is not None:
                found.append(finding)
        return found

    @staticmethod
    def _near_limit(
        kind: PlatformProblemKind, agent: Agent, now: datetime
    ) -> Finding | None:
        figures = [
            *_against(
                agent.container_processes,
                agent.container_process_limit,
                "processes its container may hold",
                NEAR_PERCENT,
                BELOW_PERCENT,
            ),
            *_against(
                agent.open_file_descriptors,
                agent.fd_limit_soft,
                "files it may have open",
                NEAR_PERCENT,
                BELOW_PERCENT,
            ),
            *_against(
                agent.container_memory_mb,
                agent.container_memory_limit_mb,
                "MiB of memory its container may use",
                MEMORY_NEAR_PERCENT,
                MEMORY_BELOW_PERCENT,
            ),
        ]
        if agent.subprocess_count is not None:
            figures.append(
                _Figure(
                    f"{agent.subprocess_count:,} processes of its own, far more than "
                    "its checks need",
                    far_over(agent.subprocess_count),
                    agent.subprocess_count < FAR_OVER * BELOW_PERCENT / NEAR_PERCENT,
                )
            )
        live = agent_live(agent, now)
        near = [figure for figure in figures if figure.near]
        between = [figure for figure in figures if not figure.below]
        if not near and not between and live:
            return None
        said = [figure.text for figure in near or between]
        return Finding(
            kind,
            str(agent.id),
            f"Agent {_name(agent)}",
            f"Holds {', and '.join(said)}" if said else "Is offline",
            subject_id=agent.id,
            lasting=NEAR_LASTS,
            in_between=not near or not live,
        )

    @staticmethod
    def _lost(kind: PlatformProblemKind, agent: Agent, now: datetime) -> Finding | None:
        said, since, latest = [], [], []
        grew_at = agent.dead_letters_grew_at
        if grew_at is not None and now - grew_at < LOST_SHOWN_FOR:
            count = agent.dead_letter_count or 0
            batches = "batch" if count == 1 else "batches"
            said.append(
                f"the server refused {count:,} report {batches} of its for good"
                if count
                else "the server refused report batches of its for good"
            )
            since.append(grew_at)
            latest.append(grew_at)
        refused_at = agent.last_future_refusal_at
        if refused_at is not None and now - refused_at < LOST_SHOWN_FOR:
            count = agent.future_refused_count
            results = "result was" if count == 1 else "results were"
            said.append(f"{count:,} {results} stamped ahead of time by its clock")
            since.append(agent.future_refused_since or refused_at)
            latest.append(refused_at)
        if not said:
            return None
        return Finding(
            kind,
            str(agent.id),
            f"Agent {_name(agent)}",
            f"Lost results: {', and '.join(said)}",
            subject_id=agent.id,
            since=min(since),
            latest=max(latest),
        )

    @staticmethod
    def _backlog(
        kind: PlatformProblemKind, agent: Agent, now: datetime
    ) -> Finding | None:
        held, oldest = agent.stored_reports_count, agent.stored_reports_oldest_timestamp
        if not held or oldest is None:
            return None
        batches = "batch" if held == 1 else "batches"
        return Finding(
            kind,
            str(agent.id),
            f"Agent {_name(agent)}",
            f"Reports, and {held:,} older {batches} of its results stay on its disk",
            subject_id=agent.id,
            marker=f"{held} {oldest}",
            lasting=BACKLOG_LASTS,
            # An agent that is offline sends nothing: that is told as such.
            in_between=not agent_live(agent, now),
        )

    # ── Providers ────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def sends_of(
        db: AsyncSession, provider: NotificationProvider
    ) -> ProviderSends:
        """How the provider's sends went last. It works again once somebody received a
        notification of its, or a test worked, and for no other reason: a send that was
        given up, or whose row was purged, says nothing of it."""
        received = await PlatformProblemCRUD.last_received_at(db, provider.id)
        if (
            provider.last_test_at is not None
            and provider.last_test_error is None
            and (received is None or provider.last_test_at > received)
        ):
            received = provider.last_test_at
        test_error = (
            provider.last_test_error
            if provider.last_test_at is not None
            and (received is None or provider.last_test_at > received)
            else None
        )
        kept_for = await SettingsCoreService.get_setting(
            db, "database.notification_logs_retention_days", 90
        )
        failed = await PlatformProblemCRUD.failed_sends(
            db,
            provider.id,
            after=received,
            # An older one is the last word on a check that is still down: what was
            # received after it may be purged.
            since=utc_now() - timedelta(days=kept_for) if kept_for > 0 else None,
            tried_often=TRIED_OFTEN,
        )
        # A row an older release stored quotes the address, whose path is a credential.
        test_error = mask_url_paths(test_error)
        if failed is not None:
            return ProviderSends(
                received,
                failed.sends,
                failed.first_at,
                mask_url_paths(failed.error),
                test_error,
            )
        if provider.provider_type is None:
            return ProviderSends(received, known="This release does not know its type")
        problem = await PlatformProblemCRUD.failing_provider(
            db, provider.id, since=received
        )
        if problem is not None:
            return ProviderSends(
                received, failing_since=problem.began_at, known=problem.detail
            )
        return ProviderSends(received, test_error=test_error)

    @staticmethod
    @spanned()
    async def an_outage_would_be_told(db: AsyncSession) -> bool:
        """Whether an alert that is on would tell of a check that goes down, through a
        provider that is on and works. The alert must cover a check that is on, where
        there is one."""
        checks = await AlertCoverageCRUD.check_facts(db, enabled_only=True)
        for alert in await AlertCRUD.list_enabled_alerts_by_trigger(
            db, tuple(OUTAGE_TRIGGERS)
        ):
            if not tells_of_a_failure(alert.trigger_config) or (
                checks and not AlertCoverageCoreService.pairs_among(alert, checks)
            ):
                continue
            for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            ):
                provider = mapping.notification_provider
                if not provider.is_enabled:
                    continue
                sends = await PlatformHealthCoreService.sends_of(db, provider)
                if sends.trouble is None:
                    return True
        return False

    # ── The server's own work ────────────────────────────────────────────────

    @staticmethod
    def _of_job(job: JobConfiguration, now: datetime) -> list[Finding]:
        failed = job.last_status == SchedulerExecutionStatus.FAILED
        detail, lasting, in_between = "", timedelta(), False
        if not job.enabled:
            if failed and 0 < job.retry_limit < job.retry_count:
                detail = (
                    f"Switched off after it failed {job.retry_count} times in a row"
                )
        elif failed and job.retry_count >= JOB_FAILURES:
            detail = f"Failed {job.retry_count} times in a row"
        elif (
            job.next_run_at is not None
            and job.next_run_at < now - JOB_OVERDUE_BY
            and (job.lease_expires_at is None or job.lease_expires_at < now)
        ):
            # After a long stop every job is, until the scheduler comes to it.
            detail = "Did not run when it was due"
            lasting = STUCK_AFTER
        elif failed:
            # Too few in a row to begin a problem, and no end of one: a person reset its
            # count, and it has not run since.
            detail, in_between = "Failed when it last ran", True
        if not detail:
            return []
        return [
            Finding(
                PlatformProblemKind.JOB_FAILING,
                job.job_key,
                f"Scheduler job {job.display_name}",
                detail,
                lasting=lasting,
                in_between=in_between,
            )
        ]

    @staticmethod
    @spanned()
    async def _policies(db: AsyncSession) -> list[Finding]:
        """The jobs of the database's own: what TimescaleDB deletes, compresses and
        brings up to date by itself."""
        trouble = await TimescalePolicyCoreService.trouble(db)
        if trouble is None:
            return []
        most = max(policy.failures for policy in trouble.policies)
        return [
            Finding(
                PlatformProblemKind.JOB_FAILING,
                POLICIES_KEY,
                "TimescaleDB's policies",
                f"{trouble.stops}. Failed {most:,} times in a row. {trouble.remedy}"
                if trouble.lasts
                else "Failed when they last ran",
                since=trouble.since,
                in_between=not trouble.lasts,
            )
        ]

    @staticmethod
    @spanned()
    async def stuck(db: AsyncSession, now: datetime) -> list[Finding]:
        """What keeps alerts from being decided, or sent."""
        kind = PlatformProblemKind.ALERTING_STUCK
        found = []
        undecided = await PlatformProblemCRUD.oldest_undecided(db)
        if undecided is not None:
            found.append(
                Finding(
                    kind,
                    "undecided",
                    "Alert decisions",
                    "Results wait to be judged by the alerts, and none is",
                    marker=undecided.key,
                    lasting=STUCK_AFTER,
                )
            )
        undelivered = await PlatformProblemCRUD.longest_due(db, now, STUCK_AFTER)
        if undelivered is not None:
            found.append(
                Finding(
                    kind,
                    "undelivered",
                    "Notification delivery",
                    "Notifications are due, and none is sent",
                    marker=undelivered.key,
                    lasting=STUCK_AFTER,
                )
            )
        return found + PlatformHealthCoreService._silent_loops()

    @staticmethod
    def _silent_loops() -> list[Finding]:
        """The loops of this process that started and end no pass."""
        return [
            Finding(
                PlatformProblemKind.ALERTING_STUCK,
                f"loop:{loop}",
                name,
                "The server's loop for it fails at every pass; its log says why",
            )
            for loop, name in _LOOPS.items()
            if (since := pass_beats.seconds_since(loop)) is not None
            and since > STUCK_AFTER.total_seconds()
        ]

    @staticmethod
    def begun(findings: Sequence[Finding]) -> list[Finding]:
        """Those that are a problem as soon as they are seen."""
        return [
            finding
            for finding in findings
            if not finding.lasting and not finding.in_between and not finding.marker
        ]
