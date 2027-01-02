"""
Web alerts service - aggregates alert data for web UI.

Provides web-specific alert operations by delegating to core services.
This layer isolates web routers from direct core service dependencies.
"""

from collections.abc import Collection
from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.models.enum_model import AlertTriggerType, UserRole
from app.schemas.alert_schema import AlertCreate, AlertResponse, AlertUpdate
from app.schemas.auth_schema import AuthedUser
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.alerts")


# The days before expiry the form offers; an alert's own are offered beside them.
_DAYS_OFFERED = frozenset({7, 14, 21, 30, 60, 90})


class AlertsViewService:
    """Web service for alert operations."""

    # How long the "snooze" button silences an alert-check pair. A presentation policy
    # (what the button promises the user), so it lives in the view, not in core.
    SNOOZE_MINUTES = 15

    @staticmethod
    @spanned(ids=("alert_id",))
    async def get_alert_form_data(
        db: AsyncSession, request: Request, alert_id: UUID | None = None
    ) -> dict[str, Any]:
        """
        Get all data needed for alert create/edit form.

        Args:
            db: Database session
            request: Request, for reversing route names into URLs
            alert_id: Alert ID for edit form, None for create form

        Returns:
            Dict with alert, providers, checks, form_action
        """
        # Get alert if editing
        alert = None
        if alert_id:
            alert = await AlertCoreService.get_alert_response(db, alert_id)

        # Get available notification providers
        providers, _ = await NotificationCoreService.list_providers(db, limit=1000)

        # The boxes ticked: an alert's own, or on a new one those offered by default.
        if alert_id:
            provider_ids, _ = await AlertCoreService.get_mapped_ids(db, alert_id)
        else:
            provider_ids = [p.id for p in providers if p.is_default_enabled]

        # Get all checks for assignment
        checks = await CheckApiCoreService.list_all_check_views(db)

        # The form posts to update when editing, create otherwise. Reverse the
        # route name so the path lives with the route, not in the template.
        form_action = (
            request.url_for("alerts.update", alert_id=alert_id).path
            if alert_id
            else request.url_for("alerts.create").path
        )

        # An SSL-expiry alert's checked thresholds: its own when it has any,
        # else the 30-day default the create form starts from.
        config = (alert.trigger_config if alert else None) or {}
        ssl_days_thresholds = config.get("days_thresholds") or [
            config.get("days_threshold", 30)
        ]

        return {
            "alert": alert,
            "providers": providers,
            "provider_ids": set(provider_ids),
            "checks": checks,
            "form_action": form_action,
            "ssl_days_thresholds": ssl_days_thresholds,
            "ssl_days_offered": sorted(
                _DAYS_OFFERED.union(
                    d for d in ssl_days_thresholds if isinstance(d, int)
                )
            ),
        }

    @staticmethod
    @spanned()
    async def create_alert(
        db: AsyncSession,
        actor: AuthedUser,
        *,
        name: str,
        description: str | None,
        trigger_type: str,
        trigger_config: dict[str, Any],
        is_enabled: bool,
        is_global: bool,
        notify_on_recovery: bool,
        resend_interval_minutes: int | None,
        max_resends: int | None,
        custom_subject: str | None,
        custom_message: str | None,
        notification_provider_ids: list[UUID],
        check_ids: list[UUID],
    ) -> AlertResponse:
        """Build the AlertCreate DTO from raw form inputs and create the alert.

        Raises:
            ValidationException: A provider or check id names none.
            AuthorizationException: A synthetic check, and `actor` is not an
                admin.
        """
        # A box posted twice is one check. The form disables the check boxes
        # under Global, so none is posted with it: one that is, is refused.
        check_ids = list(dict.fromkeys(check_ids))
        notification_provider_ids = list(dict.fromkeys(notification_provider_ids))
        await AlertCoreService.require_providers(db, notification_provider_ids)
        await AlertCoreService.require_checks(
            db, check_ids, actor_is_admin=actor.role == UserRole.ADMIN
        )
        alert_data = AlertCreate(
            name=name,
            description=description or None,
            trigger_type=AlertTriggerType(trigger_type),
            trigger_config=trigger_config,
            is_enabled=is_enabled,
            is_global=is_global,
            notify_on_recovery=notify_on_recovery,
            resend_interval_minutes=resend_interval_minutes,
            max_resends=max_resends,
            custom_subject=custom_subject or None,
            custom_message=custom_message or None,
            notification_provider_ids=notification_provider_ids,
            check_ids=check_ids,
        )
        return await AlertCoreService.create_alert_response(db, alert_data)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def update_alert(
        db: AsyncSession,
        alert_id: UUID,
        *,
        name: str,
        description: str | None,
        is_enabled: bool,
        notify_on_recovery: bool,
        resend_interval_minutes: int | None,
        max_resends: int | None,
        custom_subject: str | None,
        custom_message: str | None,
        trigger_config: dict[str, Any] | None,
        shown_provider_ids: Collection[UUID] = (),
        notification_provider_ids: Collection[UUID] = (),
    ) -> AlertResponse:
        """Build the AlertUpdate DTO from raw form inputs and update the alert.

        The form posts the name back as it is: one left unchanged is not sent,
        so an alert stored with a name the input now refuses is still edited. Of
        the alert's providers only those the form listed are changed.
        """
        stored = await AlertCoreService.get_alert_response(db, alert_id)
        if shown_provider_ids:
            await AlertsViewService._set_shown_providers(
                db, alert_id, shown_provider_ids, notification_provider_ids
            )
        if trigger_config is not None:
            trigger_config = AlertsViewService._with_what_the_form_hides(
                trigger_config, stored.trigger_config or {}
            )
        update_data = AlertUpdate(
            name=None if name.strip() == stored.name else name,
            description=description or None,
            is_enabled=is_enabled,
            notify_on_recovery=notify_on_recovery,
            resend_interval_minutes=resend_interval_minutes,
            max_resends=max_resends,
            custom_subject=custom_subject or None,
            custom_message=custom_message or None,
            trigger_config=trigger_config,
        )
        return await AlertCoreService.update_alert_response(db, alert_id, update_data)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def _set_shown_providers(
        db: AsyncSession,
        alert_id: UUID,
        shown: Collection[UUID],
        ticked: Collection[UUID],
    ) -> None:
        """Give the alert the providers ticked of those the form listed. One attached
        since the form was drawn stays; one deleted since is passed over."""
        live = {
            each.id
            for each in (await NotificationCoreService.list_providers(db, limit=1000))[
                0
            ]
        }
        current, _ = await AlertCoreService.get_mapped_ids(db, alert_id)
        wanted = [each for each in current if each not in shown]
        wanted += [
            each
            for each in dict.fromkeys(ticked)
            if each in live and each not in wanted
        ]
        if set(wanted) == set(current):
            return
        await AlertCoreService.set_providers(db, alert_id, wanted)

    @staticmethod
    def _with_what_the_form_hides(
        posted: dict[str, Any], stored: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The posted config with the stored settings the form does not show (the
        check filters, the statuses it fires on), or None when nothing changed: a
        stored config is then left as it is, one the input now refuses included."""
        hidden = ["check_filters"]
        if "consecutive_failures" in posted:
            hidden.append("on_status")
        config = {**posted, **{key: stored[key] for key in hidden if stored.get(key)}}
        if config == stored:
            return None
        if "consecutive_failures" in posted and "error" not in config.get(
            "on_status", ()
        ):
            # One that fires on no failure never could: the form counts failures.
            config["on_status"] = ["error"]
        return config

    @staticmethod
    @spanned(ids=("alert_id",))
    async def set_alert_enabled(
        db: AsyncSession, alert_id: UUID, enabled: bool
    ) -> AlertResponse:
        """Enable/disable an alert (builds the partial AlertUpdate internally)."""
        return await AlertCoreService.update_alert_response(
            db, alert_id, AlertUpdate(is_enabled=enabled)
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def delete_alert(db: AsyncSession, alert_id: UUID) -> None:
        """
        Delete an alert rule (soft delete).

        Args:
            db: Database session
            alert_id: Alert ID to delete
        """
        await AlertCoreService.delete_alert(db, alert_id, hard_delete=False)

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def snooze_alert_check(
        db: AsyncSession, alert_id: UUID, check_id: UUID, current_user: AuthedUser
    ) -> str:
        """Snooze an alert-check pair for the standard window.

        Returns the toast message the caller shows.
        """
        minutes = AlertsViewService.SNOOZE_MINUTES
        snooze = await AlertCoreService.snooze_alert_check(
            db, alert_id, check_id, minutes=minutes
        )
        logger.info(
            "User snoozed alert-check relationship",
            extra={
                "username": current_user.username,
                "user_id": str(current_user.id),
                "snoozed_until": str(snooze.snoozed_until),
                "alert_name": snooze.alert_name,
                "alert_id": str(snooze.alert_id),
                "check_name": snooze.check_name,
                "check_id": str(snooze.check_id),
            },
        )
        return f"Snoozed for {minutes} minutes"

    @staticmethod
    @spanned(ids=("check_id", "alert_id"))
    async def unsnooze_alert_check(
        db: AsyncSession, alert_id: UUID, check_id: UUID, current_user: AuthedUser
    ) -> str:
        """Clear a snooze so notifications resume; returns the toast message."""
        await AlertCoreService.unsnooze_alert_check(db, alert_id, check_id)
        logger.info(
            "User un-snoozed alert-check relationship",
            extra={"username": current_user.username, "user_id": str(current_user.id)},
        )
        return "Snooze cleared — notifications resumed"

    @staticmethod
    @spanned(ids=("alert_id",))
    async def toggle_alert_enabled(db: AsyncSession, alert_id: UUID) -> HTMLResponse:
        """Flip an alert's enabled flag and ask the page to refresh."""
        alert = await AlertCoreService.get_alert_response(db, alert_id)
        updated = await AlertsViewService.set_alert_enabled(
            db, alert_id, not alert.is_enabled
        )
        logger.info(
            "Toggled alert",
            extra={
                "alert_name": updated.name,
                "alert_id": str(updated.id),
                "is_enabled": updated.is_enabled,
            },
        )
        return HTMLResponse(
            content="", status_code=200, headers={"HX-Trigger": "refreshPage"}
        )
