"""
Registration Keys router — web UI for managing registration tokens.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.registration_keys_view_service import (
    RegistrationKeysViewService,
)
from app.shared.logger import get_logger
from app.web.deps import AdminUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.templates import templates

logger = get_logger("luxswirl.web.registration_keys")

router = APIRouter(tags=["Web UI - Registration Keys"], include_in_schema=False)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/registration-keys/create-form",
    response_class=HTMLResponse,
    name="registration_keys.new",
)
async def create_key_form(
    request: Request,
    current_user: AdminUserWeb,
) -> HTMLResponse:
    """HTMX partial — empty 'create new key' form."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/settings/registration_keys/registration_key_form.html",
        RegistrationKeysViewService.build_create_form_context(request, current_user),
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/registration-keys/create",
    response_class=HTMLResponse,
    name="registration_keys.create",
)
async def create_key(
    request: Request,
    name: Annotated[str, Form()],
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    description: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Create a new registration key and show it once in a modal."""
    enrich_span_from_user(current_user)
    context = await RegistrationKeysViewService.create_key(
        db, request, current_user, name, description
    )
    return templates.TemplateResponse(
        request,
        "partials/settings/registration_keys/registration_key_created_panel.html",
        context,
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/registration-keys/{key_id}/revoke",
    response_class=HTMLResponse,
    name="registration_keys.revoke",
)
async def revoke_key(
    request: Request,
    key_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    reason: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Revoke a registration key."""
    enrich_span_from_user(current_user)
    await RegistrationKeysViewService.revoke_key(db, current_user, key_id, reason)
    return HTMLResponse(
        content="", status_code=200, headers={"HX-Trigger": "refreshPage"}
    )


@router.delete(
    "/registration-keys/{key_id}",
    response_class=HTMLResponse,
    name="registration_keys.delete",
)
async def delete_key(
    request: Request,
    key_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    current_user: AdminUserWeb,
) -> HTMLResponse:
    """Take a registration key out of use: revoked, its record kept."""
    enrich_span_from_user(current_user)
    await RegistrationKeysViewService.delete_key(db, current_user, key_id)
    return hx_empty_with_toast("Registration key revoked; its record is kept")
