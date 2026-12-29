"""Typed FastAPI dependency aliases for the web (HTMX/Jinja) surface.

Split from the old `app/core/auth_deps.py` by SURFACE — see `app/api/deps` for
why that split matters. These refuse by REDIRECTING: `get_current_user_web`
sends an unauthenticated visitor to `/login` (preserving the requested path),
and `require_admin_web` sends a non-admin to `/?error=admin_required`. A browser
gets a page; the API's bare variants would have handed it a JSON body.

Home per FLEET-LAYOUT-STANDARD §2: `app/web/deps` for web dependency aliases.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Cookie, Depends, Header, Path, Request
from pydantic import BeforeValidator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.query_params import empty_to_none
from app.core.security import (
    get_current_user_web,
    get_optional_user,
    require_admin_web,
    require_editor_web,
)
from app.db import (
    Conditions,
    conditions_of,
    end_request_transaction,
    get_db,
    worker_session,
)
from app.schemas.auth_schema import CurrentUserDTO
from app.services.views.status_pages_view_service import StatusPagesViewService

CurrentUserWeb = Annotated[CurrentUserDTO, Depends(get_current_user_web)]
AdminUserWeb = Annotated[CurrentUserDTO, Depends(require_admin_web)]
EditorUserWeb = Annotated[CurrentUserDTO, Depends(require_editor_web)]


async def admin_sign_in_ends(
    _admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Conditions:
    """End the transaction an admin was signed in within, before the route runs: for a
    route that waits on a job, which takes sessions of its own and may take hours. The
    request holds no connection while it waits, and has no idle transaction for the
    database to end. Whoever is no admin is refused first. What let the admin in is
    handed on, for what the route commits in those sessions."""
    await end_request_transaction(db)
    return conditions_of(db)


async def require_editor_in_own_session(
    request: Request,
    session_token: Annotated[
        str | None, Cookie(alias=settings.security.session_cookie_name)
    ] = None,
) -> CurrentUserDTO:
    """An editor, as `require_editor_web`, judged in a session closed before the
    route runs: for a route that waits on something outside the database, which
    would otherwise hold the request's connection for as long as it waits."""
    async with worker_session() as db:
        user = await get_current_user_web(request, db, session_token)
    return await require_editor_web(request, user)


EditorUserWebNoSession = Annotated[
    CurrentUserDTO, Depends(require_editor_in_own_session)
]


async def require_admin_in_own_session(
    request: Request,
    session_token: Annotated[
        str | None, Cookie(alias=settings.security.session_cookie_name)
    ] = None,
) -> CurrentUserDTO:
    """An admin, judged as `require_editor_in_own_session` judges an editor."""
    async with worker_session() as db:
        user = await get_current_user_web(request, db, session_token)
    return await require_admin_web(request, user)


AdminUserWebNoSession = Annotated[CurrentUserDTO, Depends(require_admin_in_own_session)]
OptionalUserWeb = Annotated[CurrentUserDTO | None, Depends(get_optional_user)]


async def drawn_page_is_current(
    status_page_id: Annotated[UUID, Path(description="Status page UUID")],
    _editor: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    # An empty header (a client or proxy sending the name with no value) reads
    # as absent, not a 422.
    page_version: Annotated[
        datetime | None,
        BeforeValidator(empty_to_none),
        Header(alias="X-Page-Version"),
    ] = None,
) -> None:
    """A status-page edit naming an item by its position carries the page version
    it was drawn from; one the page has moved past is refused (409) before the
    route runs. Auth resolves first, so no one but an editor learns a page's state.
    Holds the page's row lock in the request's transaction until the write commits.
    """
    await StatusPagesViewService.require_drawn_version(db, status_page_id, page_version)
