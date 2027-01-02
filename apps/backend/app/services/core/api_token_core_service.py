"""
API token core service - users' bearer tokens for the admin API.

A token acts as its user, narrowed by its scopes (app/core/authorization):
it may do what both the user's role and its scopes allow, never more than
the web UI grants that user. It authenticates only while it is unrevoked and
unexpired AND its user is active and owes no password change. A login lockout does not stop it: the lockout guards the password, and
anyone who knows a username can trigger one. A password change or reset
revokes the user's tokens, as it ends their sessions.
"""

import hashlib
import secrets
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    ApiTokenEndedException,
    ApiTokenLimitException,
    NotFoundException,
)
from app.core.telemetry import spanned
from app.crud.api_token_crud import ApiTokenCRUD
from app.crud.user_crud import UserCRUD
from app.db import require_at_commit, settle
from app.models.api_token_model import ApiToken
from app.models.enum_model import ApiTokenAccess
from app.schemas.api_token_schema import (
    ApiPrincipal,
    ApiTokenCreate,
    ApiTokenResponse,
    ApiWhoAmIResponse,
)
from app.schemas.auth_schema import CurrentUserDTO
from app.services.core._acting_user import (
    is_active_admin,
    require_active_user,
    require_self_or_active_admin,
)
from app.shared.logger import get_logger
from app.shared.own_credential import API_TOKEN_PREFIX

logger = get_logger("luxswirl.services.api_tokens")

TOKEN_PREFIX = API_TOKEN_PREFIX
TOKEN_BYTES = 32
# What the token list shows of each token: the prefix and 8 more characters.
DISPLAY_LENGTH = 12
# How many live tokens (unrevoked, unexpired) one user may hold: each has a
# request budget of its own, so a user's tokens must not multiply without end.
MAX_LIVE_TOKENS = 25

# The scopes each of the web form's access choices grants.
ACCESS_SCOPES: dict[ApiTokenAccess, list[str]] = {
    ApiTokenAccess.READ: ["*:read"],
    ApiTokenAccess.WRITE: ["*:read", "*:write"],
    ApiTokenAccess.FULL: ["*"],
}


def _hash(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


class ApiTokenCoreService:
    """Create, list, revoke and authenticate API tokens."""

    @staticmethod
    @spanned()
    async def create_token(
        db: AsyncSession, user_id: UUID, data: ApiTokenCreate
    ) -> tuple[ApiTokenResponse, str]:
        """A new token for `user_id`, and its plaintext, which is never stored.

        Raises:
            AuthorizationException: the user is not active
            ApiTokenLimitException: the user holds `MAX_LIVE_TOKENS` live tokens
        """
        await ApiTokenCRUD.hold_creates(db, user_id)
        await require_active_user(db, user_id)
        live = await ApiTokenCRUD.count_live_for_user(db, user_id, utc_now())
        if live >= MAX_LIVE_TOKENS:
            raise ApiTokenLimitException(
                f"You have {live} live API tokens and a user can have at most"
                f" {MAX_LIVE_TOKENS}: revoke one to make another"
            )
        plaintext = TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
        token = ApiToken(
            user_id=user_id,
            name=data.name,
            token_hash=_hash(plaintext),
            token_prefix=plaintext[:DISPLAY_LENGTH],
            scopes=data.scopes,
            expires_at=(
                utc_now() + timedelta(days=data.expires_in_days)
                if data.expires_in_days
                else None
            ),
        )
        token = await ApiTokenCRUD.add_token(db, token)
        logger.info(
            "SECURITY AUDIT: API token created",
            extra={
                "event": "api_token_created",
                "user_id": str(user_id),
                "token_id": str(token.id),
                "token_name": token.name,
                "scopes": token.scopes,
                "expires_at": str(token.expires_at),
            },
        )
        return ApiTokenResponse.model_validate(token), plaintext

    @staticmethod
    @spanned()
    async def list_tokens(db: AsyncSession, user_id: UUID) -> list[ApiTokenResponse]:
        """`user_id`'s unrevoked tokens, newest first."""
        tokens = await ApiTokenCRUD.list_unrevoked_for_user(db, user_id)
        return [ApiTokenResponse.model_validate(t) for t in tokens]

    @staticmethod
    @spanned()
    async def revoke_token(db: AsyncSession, token_id: UUID, actor_id: UUID) -> None:
        """Revoke a token: its owner's, or any token for an admin.

        Raises:
            NotFoundException: no such token, or it is another user's and the
                actor is no active admin (the same answer, so a token's existence
                is not disclosed).
        """
        token = await ApiTokenCRUD.get_by_id(db, token_id)
        if token is None or (
            token.user_id != actor_id and not await is_active_admin(db, actor_id)
        ):
            raise NotFoundException(
                f"API token not found: {token_id}", {"token_id": str(token_id)}
            )
        if token.revoked_at is not None:
            return
        await settle(db, token.user_id)
        await ApiTokenCRUD.mark_revoked(db, token, utc_now())
        logger.info(
            "SECURITY AUDIT: API token revoked",
            extra={
                "event": "api_token_revoked",
                "token_id": str(token.id),
                "user_id": str(token.user_id),
                "revoked_by": str(actor_id),
            },
        )

    @staticmethod
    @spanned()
    async def revoke_all_for_user(
        db: AsyncSession, user_id: UUID, reason: str, *, actor_id: UUID
    ) -> int:
        """Revoke every token of `user_id` (a password change or reset, a disable).

        Raises:
            AuthorizationException: the actor is another user, and no active admin
        """
        await require_self_or_active_admin(db, actor_id, user_id)
        await settle(db, user_id)
        count = await ApiTokenCRUD.revoke_all_for_user(db, user_id, utc_now())
        if count:
            logger.info(
                "SECURITY AUDIT: API tokens revoked",
                extra={
                    "event": "api_tokens_revoked",
                    "user_id": str(user_id),
                    "token_count": count,
                    "reason": reason,
                },
            )
        return count

    @staticmethod
    @spanned()
    async def authenticate(db: AsyncSession, plaintext: str) -> ApiPrincipal | None:
        """Who `plaintext` acts as, or None when it authenticates nobody."""
        if not plaintext.startswith(TOKEN_PREFIX):
            return None
        token = await ApiTokenCRUD.get_by_hash(db, _hash(plaintext))
        now = utc_now()
        if (
            token is None
            or token.revoked_at is not None
            or (token.expires_at is not None and token.expires_at <= now)
        ):
            return None
        user = await UserCRUD.get_by_id(db, token.user_id)
        if user is None or not user.is_active or user.must_change_password:
            return None
        await ApiTokenCRUD.mark_used(db, token, now)
        return ApiPrincipal(
            user=CurrentUserDTO.model_validate(user),
            token_id=token.id,
            token_name=token.name,
            token_expires_at=token.expires_at,
            scopes=tuple(token.scopes),
        )

    @staticmethod
    @spanned()
    def hold_to_token(db: AsyncSession, principal: ApiPrincipal) -> None:
        """Have `db`, which does what `principal` asks, commit only while its token
        still signs the same user in with the same role. The call may wait long after
        it was let in, on a row another holds.

        Raises, as `db` commits:
            ApiTokenEndedException: it does not
        """

        async def still_holds(db: AsyncSession) -> None:
            role = await ApiTokenCRUD.live_role(db, principal.token_id, utc_now())
            if role != principal.user.role:
                raise ApiTokenEndedException

        require_at_commit(db, principal.user.id, still_holds)

    @staticmethod
    @spanned()
    async def is_live(db: AsyncSession, token_id: UUID, user_id: UUID) -> bool:
        """Whether the user's token still authenticates: neither revoked nor expired."""
        return await ApiTokenCRUD.is_live(db, token_id, user_id, utc_now())

    @staticmethod
    def scopes_for(access: ApiTokenAccess) -> list[str]:
        """The scopes a token created with the web form's `access` choice holds."""
        return list(ACCESS_SCOPES[access])

    @staticmethod
    def access_of(scopes: list[str]) -> ApiTokenAccess | None:
        """The access choice `scopes` match, or None for any other scope set."""
        for access, granted in ACCESS_SCOPES.items():
            if sorted(granted) == sorted(scopes):
                return access
        return None

    @staticmethod
    def who_am_i(principal: ApiPrincipal) -> ApiWhoAmIResponse:
        """The user and token an admin-API request acts as."""
        return ApiWhoAmIResponse(
            user_id=principal.user.id,
            username=principal.user.username,
            role=principal.user.role,
            token_id=principal.token_id,
            token_name=principal.token_name,
            token_expires_at=principal.token_expires_at,
            token_scopes=list(principal.scopes),
        )
