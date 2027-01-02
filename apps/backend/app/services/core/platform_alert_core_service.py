"""
Platform alert core service - the alerts about LuxSwirl itself (`platform_health`).

They live with the other alerts and send through the same providers, but cover no check
and have no scope, so the alert routes, which v1 published for alerts about checks,
neither list them nor find one by id (`AlertCoreService.get_alert_by_id`). The admin API,
MCP and the web make and change them here.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundException, ValidationException
from app.core.telemetry import spanned
from app.crud.alert_crud import AlertCRUD
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType, PlatformProblemKind
from app.schemas.alert_trigger_config_schema import (
    normalized_trigger_config,
    platform_conditions,
)
from app.schemas.platform_alert_schema import (
    PlatformAlertCreate,
    PlatformAlertList,
    PlatformAlertResponse,
    PlatformAlertUpdate,
)
from app.services.core.alert_core_service import AlertCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.platform_alert")

# The most one install has: the same conditions told to different people.
MAX_PLATFORM_ALERTS = 50


def _config(conditions: list[PlatformProblemKind]) -> dict[str, Any]:
    return normalized_trigger_config(
        AlertTriggerType.PLATFORM_HEALTH,
        {"conditions": [kind.value for kind in conditions]},
    )


class PlatformAlertCoreService:
    """List, read, make, change and delete the alerts about LuxSwirl itself."""

    @staticmethod
    @spanned()
    async def _response(db: AsyncSession, alert: Alert) -> PlatformAlertResponse:
        watched = platform_conditions(alert.trigger_config)
        return PlatformAlertResponse(
            id=alert.id,
            name=alert.name,
            description=alert.description,
            conditions=[kind for kind in PlatformProblemKind if kind in watched],
            is_enabled=alert.is_enabled,
            notify_on_recovery=alert.notify_on_recovery,
            resend_interval_minutes=alert.resend_interval_minutes,
            max_resends=alert.max_resends,
            custom_subject=alert.custom_subject,
            custom_message=alert.custom_message,
            notification_provider_ids=await AlertCRUD.list_provider_ids(db, alert.id),
            created_at=alert.created_at,
            updated_at=alert.updated_at,
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def _get(db: AsyncSession, alert_id: UUID) -> Alert:
        alert = await AlertCRUD.get_by_id(db, alert_id)
        if alert is None or alert.trigger_type != AlertTriggerType.PLATFORM_HEALTH:
            raise NotFoundException(f"Platform alert {alert_id} not found")
        return alert

    @staticmethod
    @spanned()
    async def list_alerts(db: AsyncSession) -> PlatformAlertList:
        alerts = await AlertCRUD.list_platform(db)
        return PlatformAlertList(
            items=[
                await PlatformAlertCoreService._response(db, alert) for alert in alerts
            ]
        )

    @staticmethod
    @spanned(ids=("alert_id",))
    async def get_alert(db: AsyncSession, alert_id: UUID) -> PlatformAlertResponse:
        return await PlatformAlertCoreService._response(
            db, await PlatformAlertCoreService._get(db, alert_id)
        )

    @staticmethod
    @spanned()
    async def create_alert(
        db: AsyncSession, data: PlatformAlertCreate
    ) -> PlatformAlertResponse:
        """Make one. It tells of a problem that goes on already at the next pass.

        Raises:
            ValidationException: A provider id names none, or there are too many.
        """
        provider_ids = list(dict.fromkeys(data.notification_provider_ids))
        await AlertCoreService.require_providers(db, provider_ids)
        if len(await AlertCRUD.list_platform(db)) >= MAX_PLATFORM_ALERTS:
            raise ValidationException(
                f"There can be at most {MAX_PLATFORM_ALERTS} platform alerts"
            )
        fields = data.model_dump(exclude={"conditions", "notification_provider_ids"})
        alert = await AlertCRUD.add_alert(
            db,
            Alert(
                **fields,
                trigger_type=AlertTriggerType.PLATFORM_HEALTH,
                trigger_config=_config(data.conditions),
                # Neither global nor on any check: no check's result reaches it.
                is_global=False,
            ),
            provider_ids=provider_ids,
            check_ids=(),
        )
        logger.info("Created platform alert", extra={"alert_id": str(alert.id)})
        return await PlatformAlertCoreService._response(db, alert)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def update_alert(
        db: AsyncSession, alert_id: UUID, data: PlatformAlertUpdate
    ) -> PlatformAlertResponse:
        """Change the fields sent.

        Raises:
            NotFoundException: No platform alert has the id.
            ValidationException: A provider id names none.
        """
        alert = await PlatformAlertCoreService._get(db, alert_id)
        sent = data.model_dump(exclude_unset=True)
        providers: list[UUID] | None = sent.pop("notification_provider_ids", None)
        if "conditions" in sent:
            alert.trigger_config = _config(sent.pop("conditions"))
        for name, value in sent.items():
            setattr(alert, name, value)
        if providers is not None:
            await AlertCoreService.require_providers(db, providers)
            await AlertCRUD.replace_provider_mappings(db, alert_id, providers)
        alert = await AlertCRUD.save_alert(db, alert)
        logger.info("Updated platform alert", extra={"alert_id": str(alert_id)})
        return await PlatformAlertCoreService._response(db, alert)

    @staticmethod
    @spanned(ids=("alert_id",))
    async def delete_alert(db: AsyncSession, alert_id: UUID) -> None:
        """Delete it (soft, as any alert): it tells nobody again."""
        alert = await PlatformAlertCoreService._get(db, alert_id)
        alert.soft_delete()
        logger.info("Deleted platform alert", extra={"alert_id": str(alert_id)})
