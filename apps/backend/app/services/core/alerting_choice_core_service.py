"""
Alerting choices - what an install leaves out of its alerting on purpose.

Two things keep a choice from being shown for ever as something to see to:

- a check that an alert which is on, and has somebody to tell, leaves out by its own
  `exclude_tags`, and that no other covers, was left out by a person;
- an editor accepts a finding that may be a choice (`AlertingFinding`): there is no
  alert of a kind, or some checks have none. What is broken cannot be accepted.

An accepted finding comes back when it says something worse: a check more than those
accepted. What got better in between is not accepted any more, which the watch's pass
sees to (`settle`): an alert made and deleted again is missing as it was at first.

Nothing here is read by the call that says the server is alive: that is held back while
no alert would tell of an outage, accepted or not.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import OUTAGE_TRIGGERS
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    FindingChangedException,
    NotFoundException,
    ValidationException,
)
from app.core.starter_alerts import STARTERS, missing_among
from app.crud.accepted_finding_crud import AcceptedFindingCRUD
from app.crud.alert_coverage_crud import AlertCoverageCRUD, CheckFacts
from app.crud.alerting_health_crud import AlertingHealthCRUD
from app.models.alert_model import Alert
from app.models.enum_model import AlertingFinding, StarterAlert
from app.schemas.alert_trigger_config_schema import tells_of_a_failure
from app.schemas.alerting_health_schema import (
    AcceptableFinding,
    AcceptedFindingShown,
    FindingAccept,
)
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alerting_choice")

# Which finding says that there is no alert of a kind.
_MISSING = {kind: AlertingFinding(f"missing_{kind}") for kind in StarterAlert}


def no_alert_for(kinds: Sequence[StarterAlert]) -> str:
    """That there is no alert of these kinds, in words."""
    names = ", ".join(
        STARTERS[kind].name.lower().replace("luxswirl", "LuxSwirl") for kind in kinds
    )
    return f"There is no alert for: {names}"


@dataclass(frozen=True, slots=True)
class Coverage:
    """Which checks have an alert that would tell of their outage; each list by name."""

    covered: set[UUID] = field(default_factory=set)
    uncovered: list[CheckFacts] = field(default_factory=list)
    left_out: list[CheckFacts] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Choices:
    """What of the findings is accepted, and what is left to see to."""

    accepted: list[AcceptedFindingShown]
    open: list[AcceptableFinding]
    missing: list[StarterAlert]


class AlertingChoiceCoreService:
    """Tells what was left out on purpose, and accepts a finding."""

    # ── What is so ───────────────────────────────────────────────────────────

    @staticmethod
    async def coverage(
        db: AsyncSession,
        alerts: Sequence[Alert],
        telling: set[UUID],
        *,
        enabled_only: bool = True,
    ) -> Coverage:
        """Which checks an alert that is on, and has somebody to tell (`telling`), would
        tell an outage of. Where none is covered at all, a tag that leaves every check
        out is no choice of some: they are uncovered."""
        checks = await AlertCoverageCRUD.check_facts(db, enabled_only=enabled_only)
        left = {check.id: check for check in checks}
        by_tag: set[UUID] = set()
        for alert in alerts:
            if (
                not left
                or not alert.is_enabled
                or alert.trigger_type not in OUTAGE_TRIGGERS
                or not tells_of_a_failure(alert.trigger_config)
                or alert.id not in telling
            ):
                continue
            among = list(left.values())
            by_tag |= AlertCoverageCoreService.left_out_by_tag(alert, among)
            for check_id in AlertCoverageCoreService.pairs_among(alert, among):
                del left[check_id]
        covered = {check.id for check in checks} - left.keys()
        if not covered:
            by_tag = set()
        named = sorted(left.values(), key=lambda check: check.display_name.lower())
        return Coverage(
            covered=covered,
            uncovered=[check for check in named if check.id not in by_tag],
            left_out=[check for check in named if check.id in by_tag],
        )

    @staticmethod
    async def _now(
        db: AsyncSession, *, enabled_only: bool = True
    ) -> tuple[Coverage, list[StarterAlert]]:
        alerts = await AlertingHealthCRUD.alerts(db)
        telling = await AlertingHealthCRUD.telling_alert_ids(db)
        coverage = await AlertingChoiceCoreService.coverage(
            db, alerts, telling, enabled_only=enabled_only
        )
        return coverage, missing_among({alert.trigger_type for alert in alerts})

    # ── What of it is accepted ───────────────────────────────────────────────

    @staticmethod
    async def choices(
        db: AsyncSession,
        uncovered: Sequence[CheckFacts],
        missing: Sequence[StarterAlert],
    ) -> Choices:
        """Which of these findings are accepted, and which are open."""
        rows = {row.finding: row for row in await AcceptedFindingCRUD.all(db)}
        findings = []
        if uncovered:
            count = len(uncovered)
            says = (
                f"{'1 check is' if count == 1 else f'{count} checks are'} covered by "
                "no alert that would tell of an outage"
            )
            row = rows.get(AlertingFinding.UNCOVERED_CHECKS)
            new = {check.id for check in uncovered} - set(row.check_ids if row else ())
            if row is not None and new:
                del rows[AlertingFinding.UNCOVERED_CHECKS]
                says += f", {len(new)} of them since that was accepted"
            findings.append(
                AcceptableFinding(
                    finding=AlertingFinding.UNCOVERED_CHECKS, says=says, checks=count
                )
            )
        findings += [
            AcceptableFinding(finding=_MISSING[kind], says=no_alert_for([kind]))
            for kind in missing
        ]
        return Choices(
            accepted=[
                AcceptedFindingShown(
                    **found.model_dump(),
                    accepted_by=rows[found.finding].accepted_by,
                    accepted_at=rows[found.finding].accepted_at,
                )
                for found in findings
                if found.finding in rows
            ],
            open=[found for found in findings if found.finding not in rows],
            missing=[kind for kind in missing if _MISSING[kind] not in rows],
        )

    @staticmethod
    async def accept(
        db: AsyncSession, finding: AlertingFinding, data: FindingAccept, username: str
    ) -> AcceptedFindingShown:
        """Leave what is found now as it is, on purpose.

        Raises:
            NotFoundException: It is not found now.
            ValidationException: The number of checks read is not given.
            FindingChangedException: Another number of checks is uncovered by now.
        """
        coverage, missing = await AlertingChoiceCoreService._now(db)
        check_ids = []
        if finding == AlertingFinding.UNCOVERED_CHECKS and coverage.uncovered:
            check_ids = [check.id for check in coverage.uncovered]
            if data.expected_count is None:
                raise ValidationException(
                    "expected_count is needed: how many uncovered checks are accepted"
                )
            if data.expected_count != len(check_ids):
                raise FindingChangedException(
                    f"{len(check_ids)} checks are uncovered now, not "
                    f"{data.expected_count}: look at them again"
                )
        elif finding not in {_MISSING[kind] for kind in missing}:
            raise NotFoundException(f"{finding} is not found now")
        await AcceptedFindingCRUD.put(
            db,
            finding,
            check_ids=check_ids,
            accepted_by=username,
            accepted_at=utc_now(),
        )
        logger.info(
            "Alerting finding accepted",
            extra={"finding": finding, "username": username, "checks": len(check_ids)},
        )
        choices = await AlertingChoiceCoreService.choices(
            db, coverage.uncovered, missing
        )
        return next(each for each in choices.accepted if each.finding == finding)

    @staticmethod
    async def take_back(
        db: AsyncSession, finding: AlertingFinding, username: str
    ) -> None:
        """Have it shown as something to see to again.

        Raises:
            NotFoundException: It is not accepted.
        """
        if not await AcceptedFindingCRUD.delete(db, [finding]):
            raise NotFoundException(f"{finding} is not accepted")
        logger.info(
            "Alerting finding taken back",
            extra={"finding": finding, "username": username},
        )

    @staticmethod
    async def made(db: AsyncSession, kinds: Sequence[StarterAlert]) -> None:
        """Forget that these alerts were missing on purpose: they are made."""
        if kinds:
            await AcceptedFindingCRUD.delete(db, [_MISSING[kind] for kind in kinds])

    @staticmethod
    async def settle(db: AsyncSession) -> None:
        """Forget what was accepted and is no longer so, so that it is a finding should
        it be so again. A check that is only switched off stays accepted."""
        rows = await AcceptedFindingCRUD.all(db, lock=True)
        if not rows:
            return
        coverage, missing = await AlertingChoiceCoreService._now(db, enabled_only=False)
        so_now = {_MISSING[kind] for kind in missing}
        there = {check.id for check in (*coverage.uncovered, *coverage.left_out)}
        over: list[AlertingFinding] = []
        for row in rows:
            if row.finding is None:
                # Another release's: only it knows when that is over.
                continue
            if row.finding != AlertingFinding.UNCOVERED_CHECKS:
                if row.finding not in so_now:
                    over.append(row.finding)
                continue
            left = [check_id for check_id in row.check_ids if check_id in there]
            if not left:
                over.append(row.finding)
            elif len(left) < len(row.check_ids):
                row.check_ids = left
        if over:
            await AcceptedFindingCRUD.delete(db, over)
            logger.info("Accepted findings are over", extra={"findings": over})
