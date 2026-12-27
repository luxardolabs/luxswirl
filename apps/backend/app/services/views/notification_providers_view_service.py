"""
Notification providers view service — context building for the
notification-provider admin UI.

Encapsulates: form context assembly, reading the config the form posts, toggle
fetch-then-update, and the common error-context helper used by all
endpoints.
"""

import json
from collections.abc import Collection
from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import NotificationProviderType, StarterAlert
from app.schemas.alerting_health_schema import StarterAlertsCreate
from app.schemas.auth_schema import AuthedUser
from app.schemas.notification_provider_schema import (
    MAX_RATE_LIMIT_WINDOW_MINUTES,
    NotificationProviderCreate,
    NotificationProviderInDB,
    NotificationProviderUpdate,
)
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.shared.logger import get_logger
from app.web.hx_responses import hx_empty_with_toast

logger = get_logger("luxswirl.web.services.notification_providers")


def _config_schema(
    available_types: list[dict[str, Any]], provider_type: str | None
) -> dict[str, dict[str, Any]]:
    """The config fields of a provider type; none for an unknown one."""
    for info in available_types:
        if info.get("type") == provider_type:
            schema: dict[str, dict[str, Any]] = info.get("schema", {})
            return schema
    return {}


def _posted_config(provider_type: str | None, form: dict[str, Any]) -> dict[str, Any]:
    """The config the form posts: each field the type declares, as the text it was
    typed as (the provider reads it as its type), and a box as whether it is
    ticked, since a browser posts nothing for one that is not."""
    schema = _config_schema(
        NotificationCoreService.get_available_provider_types(), provider_type
    )
    return {
        name: form.get(f"config_{name}") == "true"
        if field["type"] == "boolean"
        else form.get(f"config_{name}")
        for name, field in schema.items()
    }


def _posted_rate_limit(form: dict[str, Any]) -> dict[str, int | None]:
    """The rate limit the form posts: a blank count is no limit, and a window left
    blank is the hour a new provider starts with."""
    count = str(form.get("rate_limit_count") or "").strip()
    window = str(form.get("rate_limit_window_minutes") or "").strip()
    return {
        "rate_limit_count": int(count) if count else None,
        "rate_limit_window_minutes": int(window) if window else 60,
    }


def build_provider_config_fields(
    available_types: list[dict[str, Any]],
    selected_type: str | None,
    provider: NotificationProviderInDB | None,
) -> list[dict[str, Any]]:
    """The selected provider type's config fields, ready to render.

    The form used to find the type's schema with a selectattr filter and then
    resolve each field's current value with a dynamic `provider.config[name]`
    lookup, once per field type. Both belong here: the template should branch on
    `field.type` and render `field.value`.

    Args:
        available_types: The registry's provider metadata.
        selected_type: The type whose fields the form is showing, if any.
        provider: The provider being edited, or None when creating.

    Returns:
        One descriptor per field, with its resolved value / checked state /
        options. Empty when no type is selected or the type is unknown.
    """
    declared = _config_schema(available_types, selected_type)
    # As a send reads it, so the form shows what is in force; what it cannot read
    # of a required field is left blank to be filled in.
    config = (
        NotificationCoreService.readable_config(declared, provider.config)
        if provider
        else {}
    )

    fields = []
    for name, schema in declared.items():
        stored = config.get(name)
        has_stored = name in config
        default = schema.get("default", "")
        field_type = schema.get("type")

        if field_type == "json":
            value: Any = json.dumps(stored) if has_stored else ""
        elif field_type == "password":
            # A saved secret is re-rendered; a new one starts blank rather than
            # showing the schema default.
            value = stored if has_stored else ""
        else:
            value = stored if has_stored else (default if default is not None else "")

        fields.append(
            {
                "name": name,
                "input_name": f"config_{name}",
                "type": field_type,
                "label": schema.get("label", name),
                "required": bool(schema.get("required")),
                "placeholder": schema.get("placeholder") or "",
                "help_text": schema.get("help_text"),
                "min": schema.get("min"),
                "max": schema.get("max"),
                "value": value,
                "checked": bool(stored) if has_stored else bool(default),
                "options": [
                    {
                        "value": option["value"],
                        "label": option["label"],
                        "selected": (stored == option["value"])
                        if has_stored
                        else (default == option["value"]),
                    }
                    for option in schema.get("options", [])
                ],
            }
        )
    return fields


class NotificationProvidersViewService:
    """View-layer wrapper for /notification-providers endpoints."""

    @staticmethod
    async def build_create_form_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        provider_type: NotificationProviderType | None,
    ) -> dict[str, Any]:
        """Form context for the 'new provider' modal (or type-selector)."""
        available_types = NotificationCoreService.get_available_provider_types()
        missing = await AlertingHealthCoreService.missing(db)
        return {
            "request": request,
            "current_user": current_user,
            "provider": None,
            "starters": [
                {"value": kind.value, **AlertingHealthCoreService.described(kind)}
                for kind in missing
            ],
            # Ticked for an install with no alert at all; one that has some made its
            # choice, and is offered what it lacks.
            "starters_ticked": len(missing) == len(StarterAlert),
            "selected_type": provider_type,
            "available_types": available_types,
            "config_fields": build_provider_config_fields(
                available_types, provider_type, None
            ),
            # .path, not str(): url_for returns an absolute url from the
            # request's scheme/host, which behind TLS-terminating nginx can emit
            # http:// into an https:// page.
            "form_action": request.url_for("notification_providers.create").path,
            # Picking a type re-renders this form for that type.
            "max_rate_limit_window": MAX_RATE_LIMIT_WINDOW_MINUTES,
            "create_form_url": str(
                request.app.url_path_for("notification_providers.new")
            ),
        }

    @staticmethod
    async def build_edit_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, provider_id: UUID
    ) -> dict[str, Any]:
        """Form context for editing an existing provider."""
        provider = await NotificationCoreService.get_provider(db, provider_id)
        available_types = NotificationCoreService.get_available_provider_types()
        return {
            "request": request,
            "current_user": current_user,
            "provider": provider,
            "selected_type": provider.provider_type,
            "available_types": available_types,
            "config_fields": build_provider_config_fields(
                available_types, provider.provider_type, provider
            ),
            "max_rate_limit_window": MAX_RATE_LIMIT_WINDOW_MINUTES,
            "form_action": request.url_for(
                "notification_providers.update", provider_id=provider_id
            ).path,
        }

    @staticmethod
    async def create_provider(
        db: AsyncSession,
        form: dict[str, Any],
        starter_alerts: Collection[str] = (),
    ) -> NotificationProviderInDB:
        """Parse a create form, build the schema, delegate to core; and make the
        starter alerts ticked on it, sent through the new provider."""
        provider_data = NotificationProviderCreate(
            provider_type=form.get("provider_type", ""),
            friendly_name=form.get("friendly_name", ""),
            config=_posted_config(form.get("provider_type"), form),
            is_enabled=form.get("is_enabled") == "true",
            is_default_enabled=form.get("is_default_enabled") == "true",
            **_posted_rate_limit(form),
        )
        provider = await NotificationCoreService.create_provider(db, provider_data)
        if starter_alerts:
            await AlertingHealthCoreService.add_starters(
                db,
                StarterAlertsCreate(
                    notification_provider_ids=[provider.id],
                    alerts=[StarterAlert(kind) for kind in starter_alerts],
                ),
            )
        logger.info(
            "Created notification provider",
            extra={
                "provider_friendly_name": provider.friendly_name,
                "provider_id": str(provider.id),
            },
        )
        return provider

    @staticmethod
    async def update_provider(
        db: AsyncSession, provider_id: UUID, form: dict[str, Any]
    ) -> NotificationProviderInDB:
        """Parse an update form, build the schema, delegate to core.

        The form posts the name back as it is: one left unchanged is not sent,
        so a provider stored with a name the input now refuses is still edited.
        A setting the form does not show (one set over the API) is kept, unless
        no send can use it.
        """
        stored = await NotificationCoreService.get_provider(db, provider_id)
        name = str(form.get("friendly_name", ""))
        posted = _posted_config(stored.provider_type, form)
        declared = _config_schema(
            NotificationCoreService.get_available_provider_types(),
            stored.provider_type,
        )
        usable = NotificationCoreService.readable_config(declared, stored.config)
        not_shown = {k: v for k, v in usable.items() if k not in declared}
        update_data = NotificationProviderUpdate(
            friendly_name=None if name.strip() == stored.friendly_name else name,
            config=not_shown | posted,
            is_enabled=form.get("is_enabled") == "true",
            is_default_enabled=form.get("is_default_enabled") == "true",
            # A form drawn by an older release does not show the limit: it is kept.
            **(_posted_rate_limit(form) if "rate_limit_count" in form else {}),
        )
        provider = await NotificationCoreService.update_provider(
            db, provider_id, update_data
        )
        logger.info(
            "Updated notification provider",
            extra={
                "provider_friendly_name": provider.friendly_name,
                "provider_id": str(provider.id),
            },
        )
        return provider

    @staticmethod
    async def delete_provider(db: AsyncSession, provider_id: UUID) -> None:
        """Soft-delete a provider — pure delegation."""
        await NotificationCoreService.delete_provider(
            db, provider_id, hard_delete=False
        )
        logger.info(
            "Deleted notification provider",
            extra={"provider_id": str(provider_id)},
        )

    @staticmethod
    async def toggle_provider(
        db: AsyncSession, provider_id: UUID
    ) -> NotificationProviderInDB:
        """Read current state, flip is_enabled, persist."""
        provider = await NotificationCoreService.get_provider(db, provider_id)
        update_data = NotificationProviderUpdate(is_enabled=not provider.is_enabled)
        provider = await NotificationCoreService.update_provider(
            db, provider_id, update_data
        )
        logger.info(
            "Toggled provider",
            extra={
                "provider_friendly_name": provider.friendly_name,
                "provider_id": str(provider.id),
                "is_enabled": provider.is_enabled,
            },
        )
        return provider

    @staticmethod
    async def test_provider(provider_id: UUID) -> HTMLResponse:
        """Send a test notification and report the outcome as a toast."""
        success, error_msg = await NotificationCoreService.test_provider(provider_id)
        if success:
            return hx_empty_with_toast("Test notification sent successfully!")
        return hx_empty_with_toast(f"Test failed: {error_msg}", kind="error")
