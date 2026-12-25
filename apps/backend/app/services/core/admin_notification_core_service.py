"""
Admin notification core service - providers and notification logs as the
admin API serves them.

A viewer reads a provider without its config; an editor reads it with every
secret hidden, a webhook URL's path among them (`core/provider_config_mask.py`),
and a hidden value sent back in a change keeps the stored one. A notification log row's error has each URL cut to its
host, and its check target is shown with any credential masked, as the web
UI's log page shows them to anyone signed in.
"""

from dataclasses import replace
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.credential_mask import mask_url_paths
from app.core.exceptions import ValidationException
from app.core.http_header import without_framing
from app.core.provider_config_mask import shown_provider_config, with_stored_secrets
from app.core.synthetic_guard import SYNTHETIC
from app.core.synthetic_result import is_synthetic_error, shown_synthetic_error
from app.core.target_origin import shown_target
from app.models.enum_model import NotificationStatus, UserRole
from app.schemas.admin_notification_schema import (
    AdminNotificationLog,
    AdminProvider,
    AdminProviderCreate,
    AdminProviderUpdate,
    NotificationLogPage,
    NotificationMessage,
    ProviderPage,
    ProviderTestResult,
    ProviderTypeInfo,
)
from app.schemas.notification_log_schema import NotificationLogEntry
from app.schemas.notification_provider_schema import (
    NotificationProviderCreate,
    NotificationProviderInDB,
    NotificationProviderUpdate,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core.notification_core_service import (
    NotificationCoreService,
    kept_payload,
    notification_from_payload,
)
from app.services.core.notification_log_core_service import NotificationLogCoreService

# Where a provider connects: a secret kept from the stored config goes only there.
_DESTINATION = ("post_url", "hostname", "port", "security")


def _host_header(settings: dict[str, Any]) -> list[str]:
    """The Host a webhook's request names, its headers' or its URL's own: a shared
    front sends the request where it says."""
    headers = settings.get("additional_headers")
    named = [
        str(value).strip().lower()
        for name, value in (headers.items() if isinstance(headers, dict) else ())
        if str(name).strip().lower() == "host"
    ]
    url = str(settings.get("post_url") or "")
    return named or [url.partition("://")[2].partition("/")[0].lower()]


def _checks_certificate(settings: dict[str, Any]) -> bool:
    return bool(settings.get("verify_ssl", True)) and not settings.get(
        "ignore_tls_error", False
    )


class AdminNotificationCoreService:
    """Notification providers and the log of notification attempts."""

    @staticmethod
    def _provider(provider: NotificationProviderInDB, role: UserRole) -> AdminProvider:
        return AdminProvider(
            id=provider.id,
            provider_type=provider.provider_type,
            friendly_name=provider.friendly_name,
            is_enabled=provider.is_enabled,
            is_default_enabled=provider.is_default_enabled,
            rate_limit_count=provider.rate_limit_count,
            rate_limit_window_minutes=provider.rate_limit_window_minutes,
            config=None
            if role == UserRole.VIEWER
            else shown_provider_config(provider.config),
            created_at=provider.created_at,
            updated_at=provider.updated_at,
        )

    @staticmethod
    async def list_providers(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        provider_type: str | None = None,
    ) -> ProviderPage:
        page = max(1, page)
        providers, total = await NotificationCoreService.list_providers(
            db,
            skip=(page - 1) * per_page,
            limit=per_page,
            provider_type=provider_type,
        )
        return ProviderPage.of(
            [AdminNotificationCoreService._provider(p, role) for p in providers],
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    async def get_provider(
        db: AsyncSession, role: UserRole, provider_id: UUID
    ) -> AdminProvider:
        provider = await NotificationCoreService.get_provider(db, provider_id)
        return AdminNotificationCoreService._provider(provider, role)

    @staticmethod
    def provider_types() -> list[ProviderTypeInfo]:
        """Every provider type, with the config fields it takes."""
        return [
            ProviderTypeInfo(
                type=info["type"],
                name=info["name"],
                description=info["description"],
                config_schema=info["schema"],
                example_payload=info["example_payload"],
            )
            for info in NotificationCoreService.get_available_provider_types()
        ]

    @staticmethod
    def _reveal(
        data: NotificationProviderCreate | NotificationProviderUpdate,
        provider_type: str | None,
        stored: dict[str, Any],
    ) -> None:
        """Put the stored secrets back where `data` sends them hidden.

        Raises:
            ValidationException: A hidden value has none stored to stand for, or
                the config would send a kept one to another place, or by a
                connection that checks no certificate where it was checked.
        """
        try:
            whole, kept = with_stored_secrets(data.config or {}, stored)
        except ValueError as e:
            raise ValidationException(str(e)) from e
        headers = whole.get("additional_headers")
        if "additional_headers" in kept and isinstance(headers, dict):
            # Saved before these were refused, and hidden, so nobody can drop them.
            whole["additional_headers"] = without_framing(headers)
        if kept:
            before = AdminNotificationCoreService._settings(provider_type, stored)
            after = AdminNotificationCoreService._settings(provider_type, whole)
            if (
                any(before.get(f) != after.get(f) for f in _DESTINATION)
                or _host_header(before) != _host_header(after)
                or (_checks_certificate(before) and not _checks_certificate(after))
            ):
                raise ValidationException(
                    f"{', '.join(kept)} must be sent in full when "
                    f"{', '.join(_DESTINATION)} or a Host header change, or "
                    "certificate checks are turned off"
                )
        data.config = whole

    @staticmethod
    def _settings(provider_type: str | None, config: dict[str, Any]) -> dict[str, Any]:
        """Every setting as a send reads it, a default where none is given."""
        schema: dict[str, dict[str, Any]] = next(
            (
                info["schema"]
                for info in NotificationCoreService.get_available_provider_types()
                if info["type"] == provider_type
            ),
            {},
        )
        read = NotificationCoreService.readable_config(schema, config)
        return {
            name: read.get(name, field.get("default")) for name, field in schema.items()
        }

    @staticmethod
    async def create_provider(
        db: AsyncSession, role: UserRole, data: AdminProviderCreate
    ) -> AdminProvider:
        AdminNotificationCoreService._reveal(data, data.provider_type, {})
        provider = await NotificationCoreService.create_provider(db, data)
        return AdminNotificationCoreService._provider(provider, role)

    @staticmethod
    async def update_provider(
        db: AsyncSession,
        role: UserRole,
        provider_id: UUID,
        data: AdminProviderUpdate | NotificationProviderUpdate,
    ) -> AdminProvider:
        if data.config is not None:
            stored = await NotificationCoreService.get_provider(db, provider_id)
            AdminNotificationCoreService._reveal(
                data, stored.provider_type, stored.config
            )
        provider = await NotificationCoreService.update_provider(db, provider_id, data)
        return AdminNotificationCoreService._provider(provider, role)

    @staticmethod
    async def set_enabled(
        db: AsyncSession, role: UserRole, provider_id: UUID, *, enabled: bool
    ) -> AdminProvider:
        return await AdminNotificationCoreService.update_provider(
            db, role, provider_id, NotificationProviderUpdate(is_enabled=enabled)
        )

    @staticmethod
    async def delete_provider(db: AsyncSession, provider_id: UUID) -> None:
        """Soft-delete the provider, as the web UI does: it is sent nothing again."""
        await NotificationCoreService.delete_provider(db, provider_id)

    @staticmethod
    async def test_provider(
        provider_id: UUID, check_id: UUID | None = None
    ) -> ProviderTestResult:
        """Send the provider a test notification, of the check's latest result when
        one is named; its outcome, no URL in the error."""
        success, error = await NotificationCoreService.test_provider(
            provider_id, check_id=check_id
        )
        return ProviderTestResult(success=success, error=mask_url_paths(error))

    @staticmethod
    def _message(
        payload: dict[str, Any] | None, role: UserRole
    ) -> NotificationMessage | None:
        """What a logged notification says, as `role` reads it: a viewer reads a
        synthetic run's failure as the type of what failed alone. One still on its way
        is shown as its row will keep it. None when this release cannot read it."""
        if payload is None:
            return None
        try:
            said = notification_from_payload(
                kept_payload(notification_from_payload(payload))
            )
        except ValidationError:
            return None
        if role == UserRole.VIEWER and (
            said.check_type == SYNTHETIC or is_synthetic_error(said.error_message)
        ):
            said = replace(
                said, error_message=shown_synthetic_error(said.error_message)
            )
        return NotificationMessage(
            headline=said.headline,
            status=said.status_label,
            is_recovery=said.is_recovery,
            target=said.target,
            agent_name=said.agent_name,
            timestamp=said.timestamp,
            latency_ms=said.latency_ms,
            http_status_code=said.http_status_code,
            error=said.error_message,
            detail=said.detail,
            custom_subject=said.custom_subject,
            custom_message=said.custom_message,
        )

    @staticmethod
    def log_entry(entry: NotificationLogEntry, role: UserRole) -> AdminNotificationLog:
        """One row of the notification log, as `role` reads it."""
        return AdminNotificationLog(
            id=entry.id,
            sent_at=entry.sent_at,
            status=entry.status,
            error_message=mask_url_paths(entry.error_message),
            alert_id=entry.alert_id,
            alert_name=entry.alert_name,
            provider_name=entry.provider_name,
            check_id=entry.check_id,
            check_name=entry.display_name,
            check_type=entry.check_type,
            check_target=shown_target(entry.target, role),
            snoozed_until=entry.snoozed_until,
            message=AdminNotificationCoreService._message(entry.payload, role),
        )

    @staticmethod
    async def list_logs(
        db: AsyncSession,
        role: UserRole,
        *,
        page: int,
        per_page: int,
        status: NotificationStatus | None = None,
        alert_id: UUID | None = None,
        notification_provider_id: UUID | None = None,
        search: str | None = None,
    ) -> NotificationLogPage:
        """One page of notification attempts, newest first."""
        page = max(1, page)
        entries, total = await NotificationLogCoreService.get_logs_paginated(
            db,
            status=status.value if status else None,
            alert_id=alert_id,
            notification_provider_id=notification_provider_id,
            search=search,
            limit=per_page,
            offset=(page - 1) * per_page,
        )
        return NotificationLogPage.of(
            [AdminNotificationCoreService.log_entry(e, role) for e in entries],
            build_pagination(page=page, per_page=per_page, total=total),
        )
