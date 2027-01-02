"""
Alerting view service - the page that says whether anybody would be told, and its forms.
"""

from collections.abc import Collection
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import ValidationException
from app.core.telemetry import spanned
from app.models.enum_model import (
    AlertingFinding,
    NotificationStatus,
    PlatformProblemKind,
    StarterAlert,
)
from app.schemas.alerting_health_schema import (
    AcceptableFinding,
    AlertingHealth,
    FindingAccept,
    NamedCheck,
    ProviderHealth,
    StarterAlertsCreate,
)
from app.schemas.auth_schema import AuthedUser
from app.schemas.outside_watch_schema import OutsideWatchUpdate
from app.schemas.platform_alert_schema import (
    PlatformAlertCreate,
    PlatformAlertResponse,
    PlatformAlertUpdate,
)
from app.schemas.platform_health_schema import PlatformProblemShown
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.alive_call_core_service import (
    DEFAULT_INTERVAL_MINUTES,
    AliveCallCoreService,
)
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.platform_alert_core_service import PlatformAlertCoreService

# How long the page's button snoozes a problem: until about tomorrow.
SNOOZE_MINUTES = 24 * 60
_DAILY = 24 * 60

CONDITION_LABELS = {
    PlatformProblemKind.AGENT_NEAR_LIMIT: (
        "An agent near a limit",
        "Processes, open files or memory of its container",
    ),
    PlatformProblemKind.AGENT_LOSING_RESULTS: (
        "An agent losing results",
        "Reports the server refused for good, or stamped ahead of time",
    ),
    PlatformProblemKind.AGENT_BACKLOG: (
        "Results stuck on an agent",
        "It is online, and what it stored does not reach the server",
    ),
    PlatformProblemKind.PROVIDER_FAILING: (
        "A notification provider that fails",
        "Told through the others ticked below",
    ),
    PlatformProblemKind.JOB_FAILING: (
        "A scheduler job that fails",
        "Three times in a row, or switched off for it; TimescaleDB's own jobs too",
    ),
    PlatformProblemKind.ALERTING_STUCK: (
        "Alerting that is stuck",
        "Results nobody judges, or notifications nobody sends",
    ),
}
_STATUS_LABELS = {
    NotificationStatus.SENT: "sent",
    NotificationStatus.FAILED: "failed",
    NotificationStatus.SUPPRESSED: "suppressed",
    NotificationStatus.RATE_LIMITED: "rate limited",
}
_MB, _GB = 1024**2, 1024**3


def _size(size: int | None) -> str | None:
    if size is None:
        return None
    return f"{size / _GB:.1f} GB" if size >= _GB else f"{size / _MB:.0f} MB"


class _PathOf(Protocol):
    """The path of a route by its name, on the site being served."""

    def __call__(self, name: str, **ids: UUID | AlertingFinding) -> str: ...


class AlertingViewService:
    """Context and form handling for the Alerting page."""

    # ── The page ─────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def build_page_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Whether anybody would be told, what needs a look, and links to its fix."""
        health = await AlertingHealthCoreService.read(db, current_user.role)
        platform = await PlatformAlertCoreService.list_alerts(db)
        now = utc_now()

        def u(name: str, **ids: UUID | AlertingFinding) -> str:
            return request.url_for(name, **{k: str(v) for k, v in ids.items()}).path

        return {
            "current_user": current_user,
            "page_title": "Alerting",
            "health": health,
            "problems": [
                AlertingViewService._problem(problem, u, now=now)
                for problem in health.problems
            ],
            "providers": [
                AlertingViewService._provider(provider, u)
                for provider in health.providers
            ],
            "uncovered": AlertingViewService._links(health.uncovered, u),
            "left_out": AlertingViewService._links(health.left_out, u),
            "to_accept": [
                AlertingViewService._to_accept(each, u)
                for each in health.can_be_accepted
            ],
            "accepted": [
                {
                    "says": each.says,
                    "by": each.accepted_by,
                    "at": each.accepted_at,
                    "take_back_url": u(
                        "alerting.accepted.delete", finding=each.finding
                    ),
                }
                for each in health.accepted
            ],
            "alerts_off": ", ".join(each.alert_name for each in health.alerts_off),
            "missing": any(not each.checks for each in health.can_be_accepted),
            "platform_alerts": [
                AlertingViewService._platform_alert(alert, health, u)
                for alert in platform.items
            ],
            "week": [
                (label, health.last_days.get(status.value, 0))
                for status, label in _STATUS_LABELS.items()
            ],
            "database_size": _size(health.database_size_bytes),
            "urls": {
                "starters": u("alerting.starter_alerts.new"),
                "new_platform_alert": u("alerting.platform_alerts.new"),
                "outside_watch": u("alerting.outside_watch.edit"),
                "call_outside": u("alerting.outside_watch.call"),
                "forget_outside": u("alerting.outside_watch.delete"),
            },
        }

    @staticmethod
    def _links(checks: Collection[NamedCheck], u: _PathOf) -> list[dict[str, str]]:
        return [
            {
                "name": check.check_name,
                "href": u("checks.show", check_id=check.check_id),
            }
            for check in checks
        ]

    @staticmethod
    def _to_accept(found: AcceptableFinding, u: _PathOf) -> dict[str, str]:
        """A finding that may be a choice, and where to accept what is shown of it."""
        url = u("alerting.accepted.set", finding=found.finding)
        if found.checks:
            url += f"?expected_count={found.checks}"
        return {"says": found.says, "accept_url": url}

    @staticmethod
    def _problem(
        problem: PlatformProblemShown, u: _PathOf, *, now: datetime
    ) -> dict[str, Any]:
        snoozed = problem.snoozed_until is not None and problem.snoozed_until > now
        return {
            "subject": problem.subject,
            "detail": problem.detail,
            "began_at": problem.began_at,
            "snoozed_until": problem.snoozed_until if snoozed else None,
            "held_by": problem.held_by,
            "snooze_url": (
                u("alerting.problems.snooze", problem_id=problem.id)
                if problem.id
                else None
            ),
        }

    @staticmethod
    def _provider(provider: ProviderHealth, u: _PathOf) -> dict[str, Any]:
        if not provider.is_enabled:
            state = ("Off", "neutral")
        elif provider.failing or provider.last_test_error:
            state = ("Failing", "danger")
        elif provider.last_received_at or provider.last_test_at:
            state = ("Works", "success")
        else:
            state = ("Never tried", "warning")
        return {
            "name": provider.provider_name,
            "badge": state[0],
            "variant": state[1],
            "failing": provider.failing,
            "failing_since": provider.failing_since,
            "last_received_at": provider.last_received_at,
            "last_test_at": provider.last_test_at,
            "last_test_error": provider.last_test_error,
            "test_url": u(
                "notification_providers.test", provider_id=provider.provider_id
            ),
        }

    @staticmethod
    def _platform_alert(
        alert: PlatformAlertResponse, health: AlertingHealth, u: _PathOf
    ) -> dict[str, Any]:
        names = {each.provider_id: each.provider_name for each in health.providers}
        return {
            "id": alert.id,
            "name": alert.name,
            "is_enabled": alert.is_enabled,
            "tells_of": (
                "Everything"
                if len(alert.conditions) == len(PlatformProblemKind)
                else ", ".join(CONDITION_LABELS[kind][0] for kind in alert.conditions)
            ),
            "tells": ", ".join(
                names[each] for each in alert.notification_provider_ids if each in names
            )
            or "Nobody",
            "edit_url": u("alerting.platform_alerts.edit", alert_id=alert.id),
            "delete_url": u("alerting.platform_alerts.delete", alert_id=alert.id),
        }

    # ── An alert about LuxSwirl itself ───────────────────────────────────────

    @staticmethod
    @spanned()
    async def _providers_to_tick(db: AsyncSession) -> list[dict[str, Any]]:
        providers, _ = await NotificationCoreService.list_providers(db, limit=1000)
        return [
            {
                "id": provider.id,
                "name": provider.friendly_name,
                "is_enabled": provider.is_enabled,
                "is_default": provider.is_default_enabled,
            }
            for provider in providers
        ]

    @staticmethod
    @spanned(ids=("alert_id",))
    async def build_platform_alert_form(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        alert_id: UUID | None = None,
    ) -> dict[str, Any]:
        """The form of a new platform alert, or of one there is."""
        providers = await AlertingViewService._providers_to_tick(db)
        alert = (
            await PlatformAlertCoreService.get_alert(db, alert_id) if alert_id else None
        )
        if alert is not None:
            ticked: Collection[UUID] = alert.notification_provider_ids
            action = request.url_for(
                "alerting.platform_alerts.update", alert_id=str(alert.id)
            ).path
        else:
            ticked = [each["id"] for each in providers if each["is_default"]] or [
                each["id"] for each in providers if each["is_enabled"]
            ]
            action = request.url_for("alerting.platform_alerts.create").path
        return {
            "current_user": current_user,
            "alert": alert,
            "action": action,
            "providers": providers,
            "ticked": set(ticked),
            "conditions": [
                {
                    "value": kind.value,
                    "label": label,
                    "help": text,
                    "ticked": alert is None or kind in alert.conditions,
                }
                for kind, (label, text) in CONDITION_LABELS.items()
            ],
            "resend_minutes": (alert.resend_interval_minutes if alert else _DAILY),
        }

    @staticmethod
    @spanned(ids=("alert_id",))
    async def save_platform_alert(
        db: AsyncSession,
        *,
        alert_id: UUID | None,
        name: str,
        conditions: list[PlatformProblemKind] | None,
        provider_ids: list[UUID] | None,
        resend_interval_minutes: int | None,
        notify_on_recovery: bool,
        is_enabled: bool,
    ) -> str:
        """Make or change a platform alert; what the toast says.

        Raises:
            ValidationException: Nothing to tell of is ticked, or a provider is gone.
        """
        if not conditions:
            raise ValidationException("Tick at least one thing to be told of")
        fields: dict[str, Any] = {
            "name": name,
            "conditions": conditions,
            "notification_provider_ids": provider_ids or [],
            "resend_interval_minutes": resend_interval_minutes,
            "notify_on_recovery": notify_on_recovery,
            "is_enabled": is_enabled,
        }
        if alert_id is None:
            await PlatformAlertCoreService.create_alert(
                db, PlatformAlertCreate(**fields)
            )
            return "Alert created"
        stored = await PlatformAlertCoreService.get_alert(db, alert_id)
        if name.strip() == stored.name:
            # A name the input now refuses is still kept.
            del fields["name"]
        await PlatformAlertCoreService.update_alert(
            db, alert_id, PlatformAlertUpdate(**fields)
        )
        return "Alert saved"

    @staticmethod
    @spanned(ids=("alert_id",))
    async def delete_platform_alert(db: AsyncSession, alert_id: UUID) -> None:
        await PlatformAlertCoreService.delete_alert(db, alert_id)

    # ── The alerts an install lacks ──────────────────────────────────────────

    @staticmethod
    @spanned()
    async def build_starter_form(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The alerts there is none of, each to be made or not."""
        providers = await AlertingViewService._providers_to_tick(db)
        return {
            "current_user": current_user,
            "action": request.url_for("alerting.starter_alerts.create").path,
            "starters": await AlertingHealthCoreService.offered(db),
            "providers": providers,
            "ticked": {each["id"] for each in providers if each["is_enabled"]},
        }

    @staticmethod
    @spanned()
    async def add_starters(
        db: AsyncSession,
        alerts: list[StarterAlert] | None,
        provider_ids: list[UUID] | None,
    ) -> str:
        """Make the alerts ticked; what the toast says.

        Raises:
            ValidationException: No alert, or nobody to tell, is ticked.
        """
        if not alerts:
            raise ValidationException("Tick at least one alert")
        if not provider_ids:
            raise ValidationException(
                "Tick at least one provider: they tell nobody else"
            )
        done = await AlertingHealthCoreService.add_starters(
            db,
            StarterAlertsCreate(notification_provider_ids=provider_ids, alerts=alerts),
        )
        count = len(done.made)
        return f"{count} alert{'' if count == 1 else 's'} created"

    # ── What is left so on purpose ───────────────────────────────────────────

    @staticmethod
    @spanned()
    async def accept_finding(
        db: AsyncSession,
        finding: AlertingFinding,
        expected_count: int | None,
        current_user: AuthedUser,
    ) -> str:
        await AlertingChoiceCoreService.accept(
            db,
            finding,
            FindingAccept(expected_count=expected_count),
            current_user.username,
        )
        return "Accepted: it comes back if it gets worse"

    @staticmethod
    @spanned()
    async def take_back_finding(
        db: AsyncSession, finding: AlertingFinding, current_user: AuthedUser
    ) -> str:
        await AlertingChoiceCoreService.take_back(db, finding, current_user.username)
        return "Taken back: it needs a look again"

    # ── A problem ────────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def snooze_problem(
        db: AsyncSession, problem_id: UUID, current_user: AuthedUser, *, on: bool
    ) -> str:
        await AlertingHealthCoreService.snooze(
            db, problem_id, SNOOZE_MINUTES if on else None, current_user.username
        )
        return "Snoozed for a day" if on else "Snooze cleared"

    # ── The outside address ──────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def build_outside_form(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        watch = await AliveCallCoreService.state(db)
        return {
            "current_user": current_user,
            "watch": watch,
            "action": request.url_for("alerting.outside_watch.update").path,
            "interval_minutes": watch.interval_minutes or DEFAULT_INTERVAL_MINUTES,
        }

    @staticmethod
    @spanned()
    async def save_outside_watch(
        db: AsyncSession, *, url: str, interval_minutes: int, is_enabled: bool
    ) -> str:
        await AliveCallCoreService.configure(
            db,
            OutsideWatchUpdate(
                url=url.strip() or None,
                interval_minutes=interval_minutes,
                is_enabled=is_enabled,
            ),
        )
        return "Outside watch saved"

    @staticmethod
    @spanned()
    async def call_outside() -> tuple[str, bool]:
        """Call the address now: what the toast says, and whether it went."""
        result = await AliveCallCoreService.call_now()
        if not result.success:
            return f"The call failed: {result.error}", False
        if result.would_be_held_back:
            return (
                "The address took the call, but the server would not make it by itself "
                f"now: {result.would_be_held_back}",
                False,
            )
        return "The address took the call", True

    @staticmethod
    @spanned()
    async def forget_outside(db: AsyncSession) -> None:
        await AliveCallCoreService.forget(db)
