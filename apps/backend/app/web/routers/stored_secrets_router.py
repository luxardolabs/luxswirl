"""
Stored secrets router - web UI for the credentials checks refer to by name.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.exceptions import value_error_message
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.stored_secrets_view_service import StoredSecretsViewService
from app.web.deps import AdminUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.render import error_partial
from app.web.stored_secret_form import StoredSecretFields
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Secrets"], include_in_schema=False)

_FORM = "partials/settings/secrets/secret_form_panel.html"
_SAVED: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}


@router.get("/settings/secrets", response_class=HTMLResponse, name="secrets.index")
async def secrets_page(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Every secret, without its value."""
    enrich_span_from_user(current_user)
    context = await StoredSecretsViewService.build_page_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, "pages/settings/secrets.html", context)


@router.get("/settings/secrets/new", response_class=HTMLResponse, name="secrets.new")
async def new_secret(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = await StoredSecretsViewService.build_new_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post("/settings/secrets", response_class=HTMLResponse, name="secrets.create")
async def create_secret(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[StoredSecretFields, Depends()],
) -> Response:
    """Keep a new secret."""
    enrich_span_from_user(current_user)
    try:
        await StoredSecretsViewService.create(
            db, current_user, fields.name, fields.as_dict()
        )
    except ValueError as e:
        return error_partial(
            request,
            current_user,
            value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast("Secret saved", extra_events=_SAVED)


@router.get(
    "/settings/secrets/{secret_id}/edit",
    response_class=HTMLResponse,
    name="secrets.edit",
)
async def edit_secret(
    request: Request,
    secret_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one secret, its value's field empty."""
    enrich_span_from_user(current_user)
    context = await StoredSecretsViewService.build_edit_context(
        db, request, current_user, secret_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/settings/secrets/{secret_id}", response_class=HTMLResponse, name="secrets.update"
)
async def update_secret(
    request: Request,
    secret_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[StoredSecretFields, Depends()],
) -> Response:
    """Save the form; a value left blank stays as it is."""
    enrich_span_from_user(current_user)
    try:
        await StoredSecretsViewService.update(
            db, current_user, secret_id, fields.as_dict(), fields.drawn
        )
    except ValueError as e:
        return error_partial(
            request,
            current_user,
            value_error_message(e),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return hx_empty_with_toast("Secret saved", extra_events=_SAVED)


@router.delete(
    "/settings/secrets/{secret_id}", response_class=HTMLResponse, name="secrets.delete"
)
async def delete_secret(
    secret_id: UUID,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Delete a secret no check refers to."""
    enrich_span_from_user(current_user)
    await StoredSecretsViewService.delete(db, current_user, secret_id)
    return hx_empty_with_toast("Secret deleted")
