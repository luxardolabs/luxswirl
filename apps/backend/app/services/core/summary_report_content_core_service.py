"""
Summary report content - what a report says.

No figure is worked out here. Uptime, outages and time down are the uptime report's
(`UptimeReportCoreService`), a check's state the dashboard's (`list_checks_with_health`),
and the checks no alert covers the Alerting page's (`AlertingChoiceCoreService`), so none
of them differs from what those say. Each text is written as a viewer reads it.
"""

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import report_words as words
from app.core.exceptions import StatusPageNotFoundException
from app.core.outage_span import OutageSpan
from app.crud.alerting_health_crud import AlertingHealthCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.check_model import Check
from app.models.enum_model import (
    AlertingFinding,
    CheckType,
    ReportedState,
    ReportScope,
    UserRole,
)
from app.models.summary_report_model import SummaryReport
from app.notifications.email_templates import render_email
from app.notifications.news import one_line
from app.schemas.summary_report_schema import (
    MAX_LISTED,
    MAX_NAMED,
    NamedForALook,
    NeedsALook,
    ReportContent,
    ReportedCheck,
    ReportedPeriod,
    SummaryReportText,
)
from app.schemas.uptime_report_schema import CheckFigures, ComparedUptime
from app.services.core._result_error import error_as_read, shortened
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.outage_core_service import (
    REQUEST_SECONDS,
    STARTS_SECONDS,
    OutageCoreService,
)
from app.services.core.status_page_core_service import StatusPageCoreService
from app.services.core.uptime_report_core_service import UptimeReportCoreService

# How many checks one statement reads the health of.
READ_AT_ONCE = 5_000
_LEFT_OUT = "Left out of alerting"
_ORDER = {state: place for place, state in enumerate(ReportedState)}


@dataclass(frozen=True)
class _Standing:
    """A check, how it stands, and why a person should see to it, if one should."""

    check: Check
    state: ReportedState
    says: str | None = None

    @property
    def name(self) -> str:
        return one_line(self.check.display_name)


def _period(
    figures: Mapping[UUID, CheckFigures], names: Mapping[UUID, str]
) -> ReportedPeriod:
    """How these checks did together, as a line of the uptime report says it."""
    line = UptimeReportCoreService.overall(figures, names)
    return ReportedPeriod(
        uptime_percent=line.uptime_percent,
        outages=line.outages,
        downtime_seconds=line.downtime_seconds,
    )


class SummaryReportContentCoreService:
    """Works out what a report says, and writes it."""

    # ── Which checks ─────────────────────────────────────────────────────────

    @staticmethod
    async def _about(
        db: AsyncSession, report: SummaryReport
    ) -> tuple[Collection[UUID], str]:
        """The checks a report is about, as the dashboard and the status pages pick
        them, and that in words."""
        match report.scope:
            case ReportScope.STATUS_PAGE:
                if report.status_page_id is None:
                    return (), "a status page that was deleted"
                try:
                    page = await StatusPageCoreService.get_status_page(
                        db, report.status_page_id
                    )
                except StatusPageNotFoundException:
                    return (), "a status page that was deleted"
                shown = await UptimeReportCoreService.checks_on_page(db, page.id)
                return shown, f"the status page {one_line(page.name)}"
            case ReportScope.TAGS:
                tagged = await CheckResultCoreService.filtered_check_ids(
                    db, tags=list(report.tags)
                )
                named = ", ".join(one_line(tag) for tag in report.tags)
                return tagged, f"the checks tagged {named}"
            case ReportScope.ALL:
                return await CheckResultCoreService.filtered_check_ids(
                    db
                ), "every check"

    # ── How they stand ───────────────────────────────────────────────────────

    @staticmethod
    async def _standings(
        db: AsyncSession, ids: Collection[UUID], time_zone: str
    ) -> dict[UUID, _Standing]:
        """How each of `ids` that exists stands now."""
        wanted = set(ids)
        listed, read, total = [], 0, 1 if wanted else 0
        while read < total:
            # n-plus-one: thousands of checks a statement
            rows, total = await CheckCoreService.list_checks_with_health(
                db, with_heartbeats=True, limit=READ_AT_ONCE, offset=read
            )
            listed += [row for row in rows if row[0].id in wanted]
            read += READ_AT_ONCE
        found: dict[UUID, _Standing] = {}
        unknown: list[Check] = []
        for check, success, _, slow_ms in listed:
            if not check.enabled:
                found[check.id] = _Standing(check, ReportedState.DISABLED)
            elif success is None:
                unknown.append(check)
            elif not success:
                found[check.id] = _Standing(check, ReportedState.DOWN)
            else:
                found[check.id] = _Standing(
                    check, ReportedState.DEGRADED if slow_ms else ReportedState.UP
                )
        jobs = [
            check_id
            for check_id, each in found.items()
            if each.check.check_type == CheckType.HEARTBEAT
        ]
        for check_id in await HeartbeatActivityCRUD.late_of(db, jobs):
            check, state, says = found[check_id]
            if state == ReportedState.UP:
                found[check_id] = _Standing(check, ReportedState.LATE, says)
        found |= await SummaryReportContentCoreService._unheard(db, unknown, time_zone)
        return found

    @staticmethod
    async def _unheard(
        db: AsyncSession, checks: Sequence[Check], time_zone: str
    ) -> dict[UUID, _Standing]:
        """How each enabled check with no current result stands: it never reported, or
        went silent, or is a job waited for since it was switched on again."""
        if not checks:
            return {}
        ids = [check.id for check in checks]
        newest = await CheckResultCRUD.newest_result_times(db, ids)
        heartbeats = await HeartbeatCRUD.get_many(db, ids)
        kept_from = await AggregateRefreshCoreService.results_known_from(db)
        found = {}
        for check in checks:
            heartbeat = heartbeats.get(check.id)
            last = newest.get(check.id)
            if heartbeat is not None:
                called = heartbeat.last_call_at or last
                state = ReportedState.WAITING if called else ReportedState.NEVER
                noun = "call"
            else:
                called = last
                old = last is not None or check.created_at < kept_from
                state = ReportedState.SILENT if old else ReportedState.NEVER
                noun = "result"
            if state == ReportedState.NEVER:
                made = words.moment(check.created_at, time_zone)
                says = f"No {noun} since it was made, {made}"
            elif called is not None:
                says = f"Its last {noun} was {words.moment(called, time_zone)}"
            else:
                says = f"No {noun} in all the time results are kept"
            found[check.id] = _Standing(check, state, says)
        return found

    # ── What needs a person ──────────────────────────────────────────────────

    @staticmethod
    async def _down(
        db: AsyncSession,
        down: Sequence[_Standing],
        compared: ComparedUptime,
        now: datetime,
        time_zone: str,
        stop: float,
    ) -> list[NamedForALook]:
        """Since when each of these is down and with which error, as the outages page
        dates and a viewer reads it."""
        known = compared.known
        newest: dict[UUID, OutageSpan] = {
            each.check.id: spans[0]
            for each in down
            if known is not None and (spans := known.by_check.get(each.check.id))
        }
        if known is not None:
            await OutageCoreService.find_starts(
                db, known, list(newest.values()), now, stop=stop
            )
        failures = await OutageHistoryCRUD.results_at(
            db, [(check_id, span.last_failed_at) for check_id, span in newest.items()]
        )
        heartbeats = await HeartbeatCRUD.get_many(db, [each.check.id for each in down])
        said = []
        for each in down:
            span = newest.get(each.check.id)
            parts = []
            if span is not None:
                since = words.moment(span.started_at, time_zone)
                parts.append(f"Since {since}" + ("" if span.dated else " or earlier"))
                row = failures.get((each.check.id, span.last_failed_at))
                error = row and error_as_read(
                    row.error,
                    each.check,
                    UserRole.VIEWER,
                    metrics=row.metrics,
                    error_kind=row.error_kind,
                )
                if error:
                    parts.append(shortened(one_line(error)))
            heartbeat = heartbeats.get(each.check.id)
            if heartbeat is not None and heartbeat.last_call_at is None:
                parts.append("Its job has never called")
            said.append(
                NamedForALook(
                    check_id=each.check.id,
                    name=each.name,
                    says=". ".join(parts) or "Its last result failed",
                )
            )
        return said

    @staticmethod
    async def _uncovered(
        db: AsyncSession, standings: Mapping[UUID, _Standing]
    ) -> list[NamedForALook]:
        """The enabled checks of these whose outage no alert would tell, unless that was
        accepted, as the Alerting page finds them."""
        coverage = await AlertingChoiceCoreService.coverage(
            db,
            await AlertingHealthCRUD.alerts(db),
            await AlertingHealthCRUD.telling_alert_ids(db),
        )
        choices = await AlertingChoiceCoreService.choices(db, coverage.uncovered, ())
        if AlertingFinding.UNCOVERED_CHECKS not in {
            each.finding for each in choices.open
        }:
            return []
        return [
            NamedForALook(
                check_id=check.check_id,
                name=one_line(check.check_name),
                says="No alert would tell anybody of its outage",
            )
            for check in coverage.uncovered
            if check.check_id in standings
        ]

    @staticmethod
    async def _needs_a_look(
        db: AsyncSession,
        standings: Mapping[UUID, _Standing],
        compared: ComparedUptime,
        now: datetime,
        time_zone: str,
        stop: float,
    ) -> list[NeedsALook]:
        by_state = {
            state: sorted(
                (each for each in standings.values() if each.state == state),
                key=lambda each: each.name.lower(),
            )
            for state in (
                ReportedState.DOWN,
                ReportedState.NEVER,
                ReportedState.SILENT,
            )
        }
        down = by_state[ReportedState.DOWN]
        uncovered = await SummaryReportContentCoreService._uncovered(db, standings)
        needs = [
            NeedsALook(
                title="Down now",
                count=len(down),
                checks=await SummaryReportContentCoreService._down(
                    db, down[:MAX_NAMED], compared, now, time_zone, stop
                ),
            )
        ]
        needs += [
            NeedsALook(
                title=title,
                count=len(by_state[state]),
                checks=[
                    NamedForALook(
                        check_id=each.check.id, name=each.name, says=each.says or ""
                    )
                    for each in by_state[state][:MAX_NAMED]
                ],
            )
            for title, state in (
                ("Never reported", ReportedState.NEVER),
                ("Silent: nothing reports on it any more", ReportedState.SILENT),
            )
        ]
        needs.append(
            NeedsALook(
                title=_LEFT_OUT,
                count=len(uncovered),
                checks=uncovered[:MAX_NAMED],
            )
        )
        return [need for need in needs if need.count]

    # ── The whole ────────────────────────────────────────────────────────────

    @staticmethod
    def _headline(states: Mapping[ReportedState, int], uncovered: int) -> str:
        """How things stand, for the subject."""
        total = sum(states.values())
        if not total:
            return "no check"
        parts = [
            f"{states[state]:,} {words.STATE_WORDS[state].lower()}"
            for state in (
                ReportedState.DOWN,
                ReportedState.NEVER,
                ReportedState.SILENT,
            )
            if states.get(state)
        ]
        if uncovered:
            parts.append(f"{uncovered:,} without an alert")
        if parts:
            return ", ".join(parts)
        running = total - states.get(ReportedState.DISABLED, 0)
        up = sum(
            states.get(state, 0)
            for state in (ReportedState.UP, ReportedState.DEGRADED, ReportedState.LATE)
        )
        if running and up == running:
            return "it is up" if up == 1 else f"all {up:,} up"
        return "nothing needs a look"

    @staticmethod
    async def make(
        db: AsyncSession, report: SummaryReport, now: datetime, hours: int
    ) -> ReportContent:
        """What `report` says `now` of the last `hours`."""
        stop = OutageCoreService.stop_after(REQUEST_SECONDS)
        zone = report.time_zone
        ids, about = await SummaryReportContentCoreService._about(db, report)
        standings = await SummaryReportContentCoreService._standings(db, ids, zone)
        compared = await UptimeReportCoreService.compared(
            db, list(standings), hours, now, stop=stop - STARTS_SECONDS
        )
        before = compared.before
        needs = await SummaryReportContentCoreService._needs_a_look(
            db, standings, compared, now, zone, stop
        )
        names = {check_id: each.name for check_id, each in standings.items()}

        def worst_first(each: _Standing) -> tuple[int, float, float, str]:
            did = compared.figures[each.check.id]
            uptime = 101 if did.uptime is None else did.uptime
            return _ORDER[each.state], uptime, -did.downtime, each.name.lower()

        def alone(
            figures: Mapping[UUID, CheckFigures], check_id: UUID
        ) -> ReportedPeriod:
            return _period({check_id: figures[check_id]}, names)

        states = Counter(each.state for each in standings.values())
        known = compared.known
        uncovered = next((need.count for need in needs if need.title == _LEFT_OUT), 0)
        return ReportContent(
            name=one_line(report.name),
            about=about,
            frequency=report.frequency,
            time_zone=zone,
            made_at=now,
            since=compared.since,
            before_since=compared.before_since,
            headline=SummaryReportContentCoreService._headline(states, uncovered),
            states=dict(states),
            total=len(standings),
            needs_a_look=needs,
            overall=_period(compared.figures, names),
            overall_before=None if before is None else _period(before, names),
            checks=[
                ReportedCheck(
                    check_id=each.check.id,
                    name=each.name,
                    check_type=each.check.check_type,
                    state=each.state,
                    period=alone(compared.figures, each.check.id),
                    before=None if before is None else alone(before, each.check.id),
                )
                for each in sorted(standings.values(), key=worst_first)[:MAX_LISTED]
            ],
            outages_known_since=known.known_since if known else compared.since,
        )

    @staticmethod
    def written(content: ReportContent) -> SummaryReportText:
        """The mail that says it."""
        zone = content.time_zone
        return SummaryReportText(
            subject=words.subject(content),
            text=words.as_text(content),
            html=render_email(
                "summary_report.html",
                content=content,
                since=words.moment(content.since, zone),
                made_at=words.moment(content.made_at, zone),
                states=words.state_line(content),
                overall=words.did(content.overall),
                overall_before=(
                    words.did(content.overall_before)
                    if content.overall_before is not None
                    else None
                ),
                checks=[
                    {
                        "name": check.name,
                        "state": words.STATE_WORDS[check.state],
                        "colour": words.STATE_COLOURS[check.state],
                        "period": words.did(check.period),
                        "before": (
                            words.did(check.before)
                            if check.before is not None and check.before != check.period
                            else None
                        ),
                    }
                    for check in content.checks
                ],
                left_out=words.left_out(content),
                not_known=words.not_known(content),
            ),
            content=content,
        )
