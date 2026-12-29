"""
Security utilities - authentication and authorization.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_key import bearer_holds_agent_key
from app.core.bcrypt_secret import bcrypt_matches_threaded
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import reserve_pending_heartbeat_attempt
from app.core.recovery_secret import recovery_secret_matches
from app.core.safe_redirect import safe_redirect_target
from app.crud import admin_bootstrap_crud
from app.db import get_db, worker_session
from app.models.enum_model import AgentApprovalStatus
from app.schemas.auth_schema import CurrentUserDTO
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.registration_key_core_service import (
    RegistrationKeyCoreService,
)
from app.shared.agent_protocol import (
    AGENT_KEY_REFUSED,
    RECOVERY_SECRET_REFUSED,
    REFUSAL_HEADER,
    REGISTRATION_KEY_REFUSED,
)
from app.shared.logger import get_logger

if TYPE_CHECKING:
    from app.models.agent_model import Agent

logger = get_logger("luxswirl.security")

# Why an agent that is not active is refused, as it is told.
_REFUSED_STATUS_DETAIL = {
    AgentApprovalStatus.PENDING: "Agent registration pending approval",
    AgentApprovalStatus.REJECTED: "Agent registration was rejected",
    AgentApprovalStatus.DISABLED: "Agent access has been disabled",
    AgentApprovalStatus.PAUSED: "Agent is paused",
    AgentApprovalStatus.ARCHIVED: "Agent is archived",
}


# ========================================================================
# SESSION-BASED AUTHENTICATION (for Web UI)
# ========================================================================


async def get_current_user(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    session_token: Annotated[
        str | None, Cookie(alias=settings.security.session_cookie_name)
    ] = None,
) -> CurrentUserDTO:
    """
    Get current authenticated user from session cookie.

    Args:
        session_token: Session token from HTTP-only cookie
        db: Database session

    Returns:
        The authenticated principal as a CurrentUserDTO — never the ORM model. The
        conversion happens here, inside the request's session scope, so nothing
        downstream can lazy-load off a detached row.

    Raises:
        HTTPException: If not authenticated or session invalid

    Usage:
        @router.get("/api/v1/me")
        async def get_me(user: CurrentUser):
            return user
    """
    if not session_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated - no session cookie",
        )

    auth_service = AuthCoreService()
    session = await auth_service.verify_session(db, session_token)

    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
        )

    # Session is valid — convert to the DTO here, in session scope.
    return CurrentUserDTO.model_validate(session.user)


async def get_current_active_user(
    current_user: Annotated[CurrentUserDTO, Depends(get_current_user)],
) -> CurrentUserDTO:
    """
    Get current active user (must not be inactive or locked).

    Args:
        current_user: Current user from get_current_user

    Returns:
        Active CurrentUserDTO

    Raises:
        HTTPException: If user is inactive or locked

    Usage:
        @router.get("/api/v1/agents")
        async def list_agents(
            user: Annotated[CurrentUserDTO, Depends(get_current_active_user)],
        ):
            return agents
    """
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    if current_user.is_locked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Account is locked until {current_user.locked_until}",
        )

    return current_user


def require_role(
    *allowed_roles: str,
) -> Callable[[CurrentUserDTO], Awaitable[CurrentUserDTO]]:
    """
    Dependency factory for role-based access control.

    Args:
        *allowed_roles: Roles that are allowed (e.g., "admin", "editor")

    Returns:
        Dependency function

    Usage:
        @router.post("/api/v1/users", dependencies=[Depends(require_role("admin"))])
        async def create_user(...):
            ...

        # Or to get the user:
        @router.get("/api/v1/settings")
        async def get_settings(
            user: Annotated[
                CurrentUserDTO, Depends(require_role("admin", "editor"))
            ],
        ):
            ...
    """

    async def role_checker(
        user: Annotated[CurrentUserDTO, Depends(get_current_active_user)],
    ) -> CurrentUserDTO:
        """Check if user has required role."""
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient permissions. Required role: {' or '.join(allowed_roles)}",
            )
        return user

    return role_checker


# Convenience dependencies for common role requirements
async def require_editor(
    user: Annotated[CurrentUserDTO, Depends(get_current_active_user)],
) -> CurrentUserDTO:
    """Require editor role or higher (admin, editor)."""
    if user.role not in ("admin", "editor"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Editor or Admin access required",
        )
    return user


async def get_optional_user(
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    session_token: Annotated[
        str | None, Cookie(alias=settings.security.session_cookie_name)
    ] = None,
) -> CurrentUserDTO | None:
    """
    Get current user if authenticated, None otherwise.

    Useful for public pages that change behavior when authenticated.

    Args:
        session_token: Session token from cookie
        db: Database session

    Returns:
        CurrentUserDTO or None
    """
    if not session_token:
        return None

    try:
        # By keyword: these signatures are dependency signatures, so their
        # parameter ORDER is not part of their contract (FastAPI resolves by
        # name). A positional call here broke four public pages the moment the
        # order changed.
        return await get_current_user(db=db, session_token=session_token)
    except HTTPException:
        return None


# ========================================================================
# WEB UI SPECIFIC - REDIRECTS TO LOGIN ON AUTH FAILURE
# ========================================================================


def _is_htmx_fragment(request: Request) -> bool:
    """Whether htmx asks for a part of a page. Its history-restore request reads
    no `HX-Redirect`: it swaps in whatever whole page it is answered with."""
    return (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )


# What the dashboard says to a person a role check sent there (`?error=<code>`): the
# refused page itself is never shown, so this is the only word they get.
ROLE_REFUSALS = {
    "admin_required": "That page is for administrators.",
    "editor_required": "That page is for editors and administrators.",
}


def _web_redirect(request: Request, target: str) -> HTTPException:
    """Send a refused web request to `target`, a path on this site.

    A 307 has the browser send the same request again, so only a GET or HEAD gets
    one: a form is answered 303, or its body, a password included, would be sent
    to `target`. htmx follows any 3xx inside its own request and swaps the page it
    lands on into a fragment, so it is told to move the whole page instead.
    """
    target = safe_redirect_target(target)
    if _is_htmx_fragment(request):
        return HTTPException(
            status_code=status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": target}
        )
    return HTTPException(
        status_code=(
            status.HTTP_307_TEMPORARY_REDIRECT
            if request.method in ("GET", "HEAD")
            else status.HTTP_303_SEE_OTHER
        ),
        headers={"Location": target},
    )


def _page_to_return_to(request: Request) -> str | None:
    """The page a signed-out request came from, to land on after sign-in; None
    when it names none. A form's or a fragment's own path is no page."""
    if _is_htmx_fragment(request):
        try:
            current = urlsplit(request.headers.get("HX-Current-URL", ""))
        except ValueError:
            return None
        page = f"{current.path}?{current.query}" if current.query else current.path
        return safe_redirect_target(page, default="") or None
    return request.url.path if request.method in ("GET", "HEAD") else None


async def _unauthenticated_web_redirect(
    request: Request, db: AsyncSession
) -> HTTPException:
    """Build the redirect for an unauthenticated web request.

    First run (no user at all, FLEET-ADMIN-BOOTSTRAP-STANDARD) -> /setup, since no
    credentials exist yet. Otherwise -> /login, preserving the page the visitor
    was on. Both targets are resolved by route name.
    """
    if await admin_bootstrap_crud.count_users(db) == 0:
        return _web_redirect(request, request.app.url_path_for("admin.setup"))
    login = request.app.url_path_for("auth.login_page")
    page = _page_to_return_to(request)
    # The page rides as an encoded query value; login judges it again.
    return _web_redirect(
        request, f"{login}?{urlencode({'redirect': page})}" if page else login
    )


async def signed_out_meanwhile(request: Request) -> HTTPException | None:
    """The answer to a web request whose session ended while it ran (a password change
    or reset deletes the user's sessions), or None while it still signs the user in.

    Every signed-in request stamps its session as it commits. With the session's row
    gone, that write fails and takes the request's others with it, so nothing a form
    held open past its session asks for is written; the caller has only to say so.
    """
    token = request.cookies.get(settings.security.session_cookie_name)
    if not token:
        return None
    async with worker_session() as db:
        if not await AuthCoreService().has_ended(db, token):
            return None
        return await _unauthenticated_web_redirect(request, db)


async def get_current_user_web(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    session_token: Annotated[
        str | None, Cookie(alias=settings.security.session_cookie_name)
    ] = None,
) -> CurrentUserDTO:
    """
    Get current authenticated user for web routes.

    Redirects to /login if not authenticated (instead of returning JSON error).

    Args:
        request: FastAPI request object
        session_token: Session token from HTTP-only cookie
        db: Database session

    Returns:
        The authenticated principal as a CurrentUserDTO (converted in session scope).

    Raises:
        HTTPException redirecting to login, or /setup on first run (`_web_redirect`)
    """
    if not session_token:
        # No session: first-run -> /setup wizard, otherwise /login.
        raise await _unauthenticated_web_redirect(request, db)

    auth_service = AuthCoreService()
    session = await auth_service.verify_session(db, session_token)

    if not session:
        raise await _unauthenticated_web_redirect(request, db)

    # A seeded or reset password must be changed before any other page
    # (FLEET-ADMIN-BOOTSTRAP-STANDARD §5): login sends the user to the form, and
    # every other web route sends them back to it until they change it.
    change_password = request.app.url_path_for("auth.change_password_page")
    if session.user.must_change_password and request.url.path not in {
        change_password,
        request.app.url_path_for("auth.logout"),
    }:
        raise _web_redirect(request, f"{change_password}?required=true")

    # Session is valid — convert to the DTO here, in session scope.
    return CurrentUserDTO.model_validate(session.user)


async def require_admin_web(
    request: Request,
    current_user: Annotated[CurrentUserDTO, Depends(get_current_user_web)],
) -> CurrentUserDTO:
    """Require admin role for web routes (redirects non-admins to home)."""
    if current_user.role != "admin":
        # Redirect to home page with error message
        home = request.app.url_path_for("home.redirect")
        raise _web_redirect(request, f"{home}?error=admin_required")
    return current_user


async def require_editor_web(
    request: Request,
    current_user: Annotated[CurrentUserDTO, Depends(get_current_user_web)],
) -> CurrentUserDTO:
    """Require editor role or higher for web routes (redirects viewers to home)."""
    if current_user.role not in ("admin", "editor"):
        # Redirect to home page with error message
        home = request.app.url_path_for("home.redirect")
        raise _web_redirect(request, f"{home}?error=editor_required")
    return current_user


# Typed dependency aliases live with their SURFACE, not here: `app/api/deps`
# (refuses with 401/403) and `app/web/deps` (refuses with a redirect). The two
# differ in how they refuse, and that difference is the surface's contract.


# ========================================================================
# AGENT TOKEN AUTHENTICATION
# ========================================================================


async def authenticate_heartbeat(
    agent: Agent,
    authorization: str | None,
    recovery_secret: str | None,
    client: str,
) -> bool:
    """Authenticate a heartbeat; True when the agent's own key was used.

    An agent with its own key must present it; only a 401 from that check
    falls back to the pending credential (an approved agent that has not
    stored its key yet). Any other refusal (a paused or disabled agent)
    stands. A False here never lets the heartbeat write onto an agent that has
    its own key: core only reads that agent's status back
    (`AgentCoreService.process_heartbeat`).

    The pending credential is the agent's own recovery secret (header
    X-Agent-Recovery-Secret), issued to it alone at registration; the shared
    registration key never stands in for it. A heartbeat that sends none, one
    for an agent with no secret on record, and one whose secret a revoke
    voided (`recovery_secret_voided_at`) are refused as a wrong secret is
    (401 marked `recovery-secret`). Each credential refused
    counts against `client` for this agent alone
    (`reserve_pending_heartbeat_attempt`), past the registration budget the
    heartbeat answers 429 without checking it, and a right one leaves no count.

    A token in the agent-key format sent with no secret is refused here
    unchecked and spends nothing: an agent on a regenerated or
    revoked key keeps getting the marked 401 that sends it to its secret. That
    401 is unbudgeted, so its mark is the same whatever state the agent is in.
    """
    if agent.api_key_hash:
        try:
            await verify_agent_token(agent, authorization)
            return True
        except HTTPException as e:
            if e.status_code != 401:
                raise
    if (
        settings.security.auth_enabled
        and recovery_secret is None
        and bearer_holds_agent_key(authorization)
    ):
        # An agent with a key has already logged this, in `verify_agent_token`.
        if not agent.api_key_hash:
            logger.warning(
                "Heartbeat refused: a token in the agent-key format, and this "
                "agent has no key",
                extra={"agent_id": str(agent.id)},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid agent API key",
            headers={"WWW-Authenticate": "Bearer", REFUSAL_HEADER: AGENT_KEY_REFUSED},
        )
    attempt = reserve_pending_heartbeat_attempt(client, agent.id)
    if isinstance(attempt, int):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many refused agent credentials",
            headers={"Retry-After": str(attempt)},
        )
    refused = False
    try:
        # The pending credential is the agent's own secret alone: one sent
        # without it, one with no secret on record, and one whose secret a
        # revoke voided are refused as a wrong secret is.
        verify_agent_recovery_secret(agent, recovery_secret)
    except HTTPException:
        refused = True
        raise
    finally:
        attempt.settle(refused=refused)
    return False


def verify_agent_recovery_secret(agent: Agent, recovery_secret: str | None) -> None:
    """Refuse unless `recovery_secret` is the one issued to `agent` at registration.

    A pending agent's own credential: issued to this agent alone, so a guess at
    it is a guess at one agent, never at every install.

    Raises:
        HTTPException: 401 if the secret is missing or is not this agent's
    """
    if not settings.security.auth_enabled:
        return
    if not recovery_secret_matches(agent.recovery_secret_hash, recovery_secret):
        # Marked as the server's refusal of the secret (a revoke voids it), so
        # the agent registers again on this 401 and on no one else's.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid agent recovery secret",
            headers={
                "WWW-Authenticate": "Bearer",
                REFUSAL_HEADER: RECOVERY_SECRET_REFUSED,
            },
        )


# A refusal of the shared registration key, marked as the server's: the
# agent needs another LUXSWIRL_AUTH_KEY.
_REGISTRATION_KEY_REFUSAL = {
    "WWW-Authenticate": "Bearer",
    REFUSAL_HEADER: REGISTRATION_KEY_REFUSED,
}


async def verify_registration_token(
    authorization: Annotated[str | None, Header()] = None,
    db: AsyncSession | None = None,
) -> str:
    """
    Verify registration token (shared token for agent registration and recovery).

    Args:
        authorization: Authorization header value
        db: Database session for token validation

    Returns:
        Valid token

    Raises:
        HTTPException: If token is invalid

    Example:
        Used for initial agent registration and key recovery
    """
    if not settings.security.auth_enabled:
        return "disabled"

    if authorization is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers=dict(_REGISTRATION_KEY_REFUSAL),
        )

    # Extract token from "Bearer <token>"
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected: Bearer <token>",
            headers=dict(_REGISTRATION_KEY_REFUSAL),
        )

    token = parts[1]

    # Validate against registration keys in database
    if db is not None:
        reg_key = await RegistrationKeyCoreService.verify_key_and_update_usage(
            db, token
        )
        if reg_key:
            logger.info(
                "Valid registration token used",
                extra={
                    "reg_key_name": reg_key.name,
                    "reg_key_id": str(reg_key.id),
                },
            )
            return token

    # Token not found or invalid
    logger.warning("Invalid registration token attempt")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid registration token",
        headers=dict(_REGISTRATION_KEY_REFUSAL),
    )


async def verify_recovery_registration_key(
    agent_id: UUID, authorization: str | None, db: AsyncSession
) -> None:
    """The registration-key half of an agent's key recovery, audited.

    The other half, the agent's own recovery secret, is checked in core. A
    refusal here is a failed recovery, so it is a SECURITY AUDIT line like the
    ones core writes.
    """
    try:
        await verify_registration_token(authorization, db)
    except HTTPException as refused:
        logger.warning(
            "SECURITY AUDIT: Agent key recovery refused",
            extra={
                "event": "agent_key_recovery_refused",
                "agent_id": str(agent_id),
                "reason": "registration_key",
            },
        )
        # verify_registration_token refuses only with 401; say so here.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=refused.detail,
            headers=refused.headers,
        ) from None


async def verify_agent_token(
    agent: Agent,
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """
    Verify agent-specific API token and check approval status.

    Authentication flow:
    1. Extract token from Authorization header
    2. If agent has agent-specific key (api_key_hash):
       - Validate token against agent.api_key_hash using bcrypt
       - Update api_key_last_used on success
    4. If agent has no key (newly approved):
       - This shouldn't happen - keys are auto-generated on approval
       - Return 401 and instruct to call /get-api-key endpoint
    5. Check agent approval_status: only an active agent is let in

    Args:
        agent: The already-resolved agent to authenticate
        authorization: Authorization header value

    Returns:
        Valid token

    Raises:
        HTTPException: If token is invalid or agent status prevents access
    """
    if not settings.security.auth_enabled:
        return "disabled"

    if authorization is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Extract token from "Bearer <token>"
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = parts[1]

    # Check if agent has an agent-specific key
    if agent.api_key_hash:
        # Validate token against agent's specific key
        try:
            is_valid = await bcrypt_matches_threaded(token, agent.api_key_hash)
        except Exception:
            logger.exception(
                "Error verifying agent key",
                extra={"agent_id": str(agent.id)},
            )
            is_valid = False

        if not is_valid:
            logger.warning(
                "Invalid agent-specific key attempt",
                extra={"agent_id": str(agent.id)},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid agent API key",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Update last used timestamp — get_db() will commit on request return.
        agent.api_key_last_used = utc_now()

        logger.debug(
            "Agent authenticated with agent-specific key",
            extra={"agent_id": str(agent.id)},
        )

    else:
        # Agent has no agent-specific key yet
        # This shouldn't happen if approval flow is working correctly
        logger.error(
            "Agent has no API key hash - approval flow issue",
            extra={"agent_id": str(agent.id)},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Agent has no API key. Contact administrator to regenerate key.",
        )

    # Only an active agent is let in; any other status, one added later
    # included, is refused.
    if agent.approval_status != AgentApprovalStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_REFUSED_STATUS_DETAIL.get(
                agent.approval_status, "Agent is not active"
            ),
        )

    return token
