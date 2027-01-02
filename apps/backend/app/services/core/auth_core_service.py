"""
Auth Service - handles authentication, session management, and security.
"""

import hashlib
import secrets
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AuthorizationException,
    LoginBusyException,
    NotFoundException,
    SessionEndedException,
    UserNotFoundException,
    ValidationException,
)
from app.core.storable_text import storable_text
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.session_crud import SessionCRUD
from app.crud.user_crud import UserCRUD
from app.db import require_at_commit, settle
from app.models.session_model import Session
from app.models.user_model import User
from app.schemas.auth_schema import CurrentUserResponse, SessionResponse
from app.services.core._acting_user import (
    require_active_admin,
    require_self_or_active_admin,
)
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.mcp_audit_core_service import (
    storable_address,
    storable_user_agent,
)
from app.services.core.password_core_service import (
    PasswordCoreService,
    normalized_password,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.auth")

# PostgreSQL lock_not_available: a row lock not granted within lock_timeout.
_LOCK_NOT_AVAILABLE = "55P03"

# The id a sign-in for an unknown username re-reads: user ids are random (uuid4),
# so none is the nil UUID.
_NO_USER_ID = UUID(int=0)


def _lock_wait_ran_out(exc: DBAPIError) -> bool:
    """Whether `exc` is PostgreSQL's lock_not_available: a sign-in lock wait
    that ran past LOGIN_LOCK_WAIT_MS."""
    return _LOCK_NOT_AVAILABLE in (
        getattr(exc.orig, "sqlstate", None),
        getattr(exc.orig, "pgcode", None),
    )


class AuthCoreService:
    """Service for authentication and session management."""

    # Security constants
    SESSION_TOKEN_BYTES = 32  # 256 bits of entropy
    MAX_FAILED_ATTEMPTS = 5
    ACCOUNT_LOCK_DURATION_MINUTES = 30
    SESSION_LIFETIME_DAYS = 7
    PASSWORD_BCRYPT_ROUNDS = PasswordCoreService.PASSWORD_BCRYPT_ROUNDS
    # How long a sign-in waits behind other sign-ins for the same username (each
    # holds its lock through its bcrypt check) before it is refused as busy
    # (429). Below the web pool's 5 s statement_timeout, whose expiry is a 500.
    LOGIN_LOCK_WAIT_MS = 3000

    # Password hashing and the password policy live in PasswordCoreService
    # (which the admin bootstrap imports, so this service can call its sign-in);
    # the names stay here for every caller.
    validate_password_complexity = staticmethod(
        PasswordCoreService.validate_password_complexity
    )
    hash_password = staticmethod(PasswordCoreService.hash_password)
    verify_password = staticmethod(PasswordCoreService.verify_password)
    hash_password_threaded = staticmethod(PasswordCoreService.hash_password_threaded)
    verify_password_threaded = staticmethod(
        PasswordCoreService.verify_password_threaded
    )

    @staticmethod
    def generate_session_token() -> str:
        """
        Generate cryptographically secure session token.

        Returns:
            Hex-encoded random token (64 characters)
        """
        return secrets.token_hex(AuthCoreService.SESSION_TOKEN_BYTES)

    @staticmethod
    def hash_token(token: str) -> str:
        """
        Hash token using SHA-256 for storage.

        Args:
            token: Plain token

        Returns:
            SHA-256 hash as hex string
        """
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    # The decoy a refused sign-in is checked against, so a refusal costs what a
    # wrong password costs (no username enumeration by timing). Made at import,
    # by the current hasher and cost, from a secret nothing keeps: no hash is
    # committed, and no password matches it.
    _FAKE_PASSWORD_HASH = PasswordCoreService.hash_password(secrets.token_urlsafe(32))

    @spanned()
    async def _user_for_login(
        self,
        db: AsyncSession,
        username: str,
        password: str,
        *,
        client_ip: str | None,
        user_agent: str | None,
    ) -> User | None:
        """The user row a sign-in judges, locked to this transaction.

        Raises:
            LoginBusyException: If other sign-ins for the username held it past
                LOGIN_LOCK_WAIT_MS
        """
        try:
            return await UserCRUD.get_by_username_for_login(
                db, username, lock_wait_ms=self.LOGIN_LOCK_WAIT_MS
            )
        except DBAPIError as exc:
            record_exception_in_span(exc)
            if not _lock_wait_ran_out(exc):
                raise
            # Security: the refusal costs a bcrypt check like any other answer.
            await self.verify_password_threaded(password, self._FAKE_PASSWORD_HASH)
            logger.warning(
                "Login attempt refused: sign-ins for the username are queued",
                extra={
                    "event": "auth.failure.busy",
                    "username": username,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
            raise LoginBusyException() from exc

    @spanned()
    async def _count_failure(
        self,
        db: AsyncSession,
        user: User,
        security_settings: dict[str, Any],
        *,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> int:
        """Count one wrong password where it is stored, locking the account at
        the limit (DB settings): a concurrent failure waits and adds to it.
        Logs the lock when this failure reached it; returns the limit.

        unguarded: nobody is signed in to act, and the user is the account whose
        password was wrong.
        """
        max_attempts: int = security_settings["max_failed_attempts"]
        lock_duration = security_settings["account_lock_duration_minutes"]
        await UserCRUD.record_failed_login(
            db,
            user,
            max_attempts=max_attempts,
            lock_until=utc_now() + timedelta(minutes=lock_duration),
        )
        if user.failed_login_attempts >= max_attempts:
            logger.warning(
                "Account locked due to too many failed attempts",
                extra={
                    "event": "auth.account_locked",
                    "locked_until": str(user.locked_until),
                    "lock_duration_minutes": lock_duration,
                    "username": user.username,
                    "user_id": str(user.id),
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
        return max_attempts

    @spanned()
    async def authenticate_user(
        self,
        db: AsyncSession,
        username: str,
        password: str,
        *,
        client: str,
        device: str | None,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> CurrentUserResponse | None:
        """
        Authenticate user by username and password.

        Handles account locking and failed attempt tracking.

        Security: Uses constant-time response to prevent username enumeration
        via timing attacks. Always performs bcrypt verification even for
        non-existent users using a fake hash.

        Args:
            db: Database session
            username: Username
            password: Plain text password
            client: The connection's own address, for the sign-in throttle
            device: The request's device cookie (DEVICE_COOKIE_NAME), None when
                it sent none, handed to the admin bootstrap's sign-in, which
                judges it against the account's last password set
            client_ip: Real client IP (trusted-proxy-aware) for audit logging
            user_agent: User-Agent header for audit logging

        Returns:
            User object if authentication successful, None otherwise
        """
        # Get security settings from database
        security_settings = await SettingsCoreService.get_security_settings(db)

        # No user has a username no column can hold; it is an unknown user.
        # Sign-ins for one username are serialised before bcrypt, whether or not
        # it names a user: a concurrent sign-in waits, then reads the failure
        # count and lock this one commits, so no guess is checked against the
        # real hash past the limit, and the queue says nothing of who exists.
        queued = (
            await self._user_for_login(
                db, username, password, client_ip=client_ip, user_agent=user_agent
            )
            if storable_text(username)
            else None
        )
        # The password is verified, and the session issued, on the row read under
        # its lock in this transaction itself, outside the queue's savepoint
        # (FLEET-AUTH-SESSION-STANDARD §1.2): a reset or revoke that committed
        # before the queue let this sign-in through is what it judges, and none
        # can commit before the session is issued. An unknown username sends the
        # same re-read, by an id no user has, so a refused sign-in sends the same
        # statements up to the password check whether or not the account exists;
        # whatever that read returns, an unknown username signs in as no one.
        reread = await UserCRUD.get_by_id_for_update(
            db, queued.id if queued is not None else _NO_USER_ID
        )
        user = reread if queued is not None else None

        if not user:
            # Security: Always run bcrypt verification even for non-existent users
            # to maintain constant timing and prevent username enumeration
            await self.verify_password_threaded(password, self._FAKE_PASSWORD_HASH)
            logger.warning(
                "Login attempt for non-existent user",
                extra={
                    "event": "auth.failure.unknown_user",
                    "username": username,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
            return None

        # Check if account is locked
        if user.is_locked:
            # Security: Run bcrypt to maintain constant timing
            await self.verify_password_threaded(password, self._FAKE_PASSWORD_HASH)
            logger.warning(
                "Login attempt for locked account",
                extra={
                    "event": "auth.failure.locked",
                    "locked_until": str(user.locked_until),
                    "username": username,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
            return None

        # Check if account is active
        if not user.is_active:
            # Security: Run bcrypt to maintain constant timing
            await self.verify_password_threaded(password, self._FAKE_PASSWORD_HASH)
            logger.warning(
                "Login attempt for inactive account",
                extra={
                    "event": "auth.failure.inactive",
                    "username": username,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
            return None

        # The password is checked by the fleet's one sign-in
        # (AdminBootstrapCoreService.sign_in, FLEET-ADMIN-BOOTSTRAP-STANDARD):
        # it judges the row this transaction holds locked, refuses one whose
        # hash a reset or change replaced, and throttles repeated failures. The
        # session is issued only on the user it returns.
        signed_in = await AdminBootstrapCoreService().sign_in(
            db, username, password, client=client, device=device
        )
        if signed_in is None or signed_in.id != user.id:
            max_attempts = await self._count_failure(
                db,
                user,
                security_settings,
                client_ip=client_ip,
                user_agent=user_agent,
            )
            logger.warning(
                "Failed login attempt",
                extra={
                    "event": "auth.failure.bad_password",
                    "attempt": user.failed_login_attempts,
                    "max_attempts": max_attempts,
                    "username": username,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                },
            )
            return None

        # Authentication successful - reset failed attempts
        user = signed_in
        user.failed_login_attempts = 0
        user.locked_until = None
        user.last_login_at = utc_now()
        return CurrentUserResponse.model_validate(user)

    @spanned()
    async def create_session(
        self,
        db: AsyncSession,
        user_id: UUID,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[SessionResponse, str]:
        """
        Create a new session for user.

        Args:
            db: Database session
            user_id: The authenticated user's id. Taking the id rather than the
                ORM row is what lets the web seam hold a DTO — see
                `luxarch --playbook view-seam`.
            ip_address: IP address of client; kept when it is one
            user_agent: User agent string, cut as an audit row keeps it

        Returns:
            Tuple of (Session object, plain session token)

        Raises:
            NotFoundException: No user has the id.
            AuthorizationException: The account is disabled.
        """
        # Re-read the user for the audit line below; the caller hands us an id.
        user = await UserCRUD.get_by_id(db, user_id)
        if user is None:
            raise NotFoundException(f"User {user_id} not found")
        if not user.is_active:
            raise AuthorizationException("This account is not active")

        # Get security settings from database
        security_settings = await SettingsCoreService.get_security_settings(db)
        session_lifetime_days = security_settings["session_lifetime_days"]

        # Generate secure token
        token = self.generate_session_token()
        token_hash = self.hash_token(token)

        # Create session with configured lifetime
        session = Session(
            user_id=user_id,
            token_hash=token_hash,
            expires_at=utc_now() + timedelta(days=session_lifetime_days),
            ip_address=storable_address(ip_address),
            user_agent=storable_user_agent(user_agent),
            last_activity_at=utc_now(),
        )

        session = await SessionCRUD.add_session(db, session)

        logger.info(
            "Created session for user",
            extra={
                "username": user.username,
                "user_id": str(user.id),
                "session_id": str(session.id),
                "expires_at": str(session.expires_at),
                "session_lifetime_days": session_lifetime_days,
            },
        )

        return SessionResponse.model_validate(session), token

    @spanned()
    async def verify_session(self, db: AsyncSession, token: str) -> Session | None:
        """
        Verify session token and return session if valid.

        `db` then commits only while the session is still there, and stamps its last
        activity as it does: a password change or reset, a disable or a new role
        deletes it, and a request already past this check writes nothing.

        Args:
            db: Database session
            token: Plain session token

        Returns:
            Session object if valid, None otherwise
        """
        token_hash = self.hash_token(token)

        # Get session by token hash
        session = await SessionCRUD.get_by_token_hash(db, token_hash)

        if not session:
            return None

        # Check if session is valid
        if not session.is_valid:
            logger.debug(
                "Invalid session",
                extra={"session_id": str(session.id)},
            )
            return None

        session_id = session.id

        async def still_there(db: AsyncSession) -> None:
            if not await SessionCRUD.stamp(db, session_id, utc_now()):
                raise SessionEndedException

        require_at_commit(db, session.user_id, still_there)
        return session

    @spanned()
    async def logout(self, db: AsyncSession, token: str) -> bool:
        """
        Logout user by deleting session.

        Args:
            db: Database session
            token: Plain session token

        Returns:
            True if logout successful
        """
        token_hash = self.hash_token(token)

        # Get and delete session
        session = await SessionCRUD.get_by_token_hash(db, token_hash)

        if session:
            user_id = session.user_id
            await settle(db, user_id)
            await SessionCRUD.delete_session(db, session)
            logger.info(
                "User logged out",
                extra={
                    "event": "auth.logout",
                    "user_id": str(user_id),
                    "session_id": str(session.id),
                },
            )
            return True

        return False

    @spanned()
    async def end_held_session(
        self,
        db: AsyncSession,
        token: str,
        *,
        user_id: UUID,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """End the session a browser still holds as it signs in again.

        Args:
            db: Database session
            token: The browser's plain session token; one no session has is ignored
            user_id: The user signing in, for audit logging
            ip_address: Client IP address, for audit logging
            user_agent: Client user agent, for audit logging

        Raises:
            LoginBusyException: If a request still running on that session held
                it past LOGIN_LOCK_WAIT_MS
        """
        try:
            session = await SessionCRUD.get_by_token_hash_locked(
                db, self.hash_token(token), lock_wait_ms=self.LOGIN_LOCK_WAIT_MS
            )
        except DBAPIError as exc:
            record_exception_in_span(exc)
            if not _lock_wait_ran_out(exc):
                raise
            logger.warning(
                "Login attempt refused: a request still runs on the browser's session",
                extra={
                    "event": "auth.failure.busy",
                    "user_id": str(user_id),
                    "client_ip": ip_address,
                    "user_agent": user_agent,
                },
            )
            raise LoginBusyException(
                "This browser's last session is still finishing a request. "
                "Try again in a moment."
            ) from exc
        if session is None:
            return
        await SessionCRUD.delete_session(db, session)
        logger.info(
            "Session ended by a new sign-in from its browser",
            extra={
                "event": "auth.session.replaced",
                "user_id": str(session.user_id),
                "session_id": str(session.id),
            },
        )

    @spanned()
    async def get_user_sessions(
        self, db: AsyncSession, user_id: UUID
    ) -> list[SessionResponse]:
        """
        Get all active sessions for a user.

        Args:
            db: Database session
            user_id: User UUID

        Returns:
            The user's active sessions (never their tokens)
        """
        return [
            SessionResponse.model_validate(s)
            for s in await SessionCRUD.list_active_for_user(db, user_id)
        ]

    @spanned()
    async def logout_all_sessions(
        self, db: AsyncSession, user_id: UUID, *, actor_id: UUID
    ) -> int:
        """
        Logout all sessions for a user: their own, or any user's for an admin.

        Args:
            db: Database session
            user_id: User UUID
            actor_id: Who asks

        Returns:
            Number of sessions deleted

        Raises:
            AuthorizationException: The actor is another user, and no active admin.
        """
        await require_self_or_active_admin(db, actor_id, user_id)
        # The user row first: a sign-in in flight holds it until its session is
        # committed, so the purge waits for that session and ends it as well.
        await UserCRUD.lock_row(db, user_id)
        # Before the delete, which would leave nothing to judge: a request whose own
        # session ended while it waited for that row ends no other, and changes nothing.
        await settle(db, user_id)
        count = await SessionCRUD.delete_active_for_user(db, user_id)

        logger.info(
            "Logged out all sessions for user",
            extra={
                "event": "auth.logout_all",
                "user_id": str(user_id),
                "session_count": count,
            },
        )
        return count

    @spanned()
    async def cleanup_expired_sessions(self, db: AsyncSession) -> int:
        """
        Delete all expired sessions (background task).

        Args:
            db: Database session

        Returns:
            Number of sessions deleted
        """
        count = await SessionCRUD.delete_expired(db)

        if count > 0:
            logger.info(
                "Cleaned up expired sessions",
                extra={"session_count": count},
            )

        return count

    @spanned()
    async def change_password(
        self, db: AsyncSession, user_id: UUID, current_password: str, new_password: str
    ) -> bool:
        """
        Change user password.

        unguarded: a user changes their own password, and proves it is theirs with the
        current one.

        Args:
            db: Database session
            user_id: Id of the user whose password is changing
            current_password: Current password (for verification)
            new_password: New password

        Returns:
            True if password changed successfully

        Raises:
            ValueError: If the user is gone, the current password is incorrect, or the
                new password doesn't meet complexity requirements
        """
        # The new password is held to the policy before the current one is
        # checked, so a policy refusal is the same answer for a right and a
        # wrong current password: a stolen session cannot use it to test
        # guesses without changing anything.
        valid, error_message = await self.validate_password_complexity(db, new_password)
        if not valid:
            raise ValueError(error_message)
        # A change must leave a password nobody else was told: after an admin
        # reset the current password is the one the admin chose. This compares
        # the two submitted fields, not the stored hash, so it answers the same
        # for a right and a wrong current password; in the form that is hashed,
        # so the same password in another spelling is no new password.
        if normalized_password(new_password) == normalized_password(current_password):
            raise ValueError("New password must differ from the current password")

        # Core takes an id and refetches — the web layer's DTO never enters core, so the
        # row mutated below is always a live, session-attached ORM object.
        # The current password is checked as a sign-in checks a password, under
        # the same locks (so a sign-in with the old password waits for this
        # change and is then checked against the new hash) and on the same
        # failed-attempt budget: a stolen session cannot guess past the lockout.
        try:
            queued = await UserCRUD.get_by_id_for_login(
                db, user_id, lock_wait_ms=self.LOGIN_LOCK_WAIT_MS
            )
        except DBAPIError as exc:
            record_exception_in_span(exc)
            if not _lock_wait_ran_out(exc):
                raise
            # Security: the refusal costs a bcrypt check like any other answer.
            await self.verify_password_threaded(
                current_password, self._FAKE_PASSWORD_HASH
            )
            logger.warning(
                "Password change refused: sign-ins for the account are queued",
                extra={"event": "auth.password_change.busy", "user_id": str(user_id)},
            )
            raise LoginBusyException() from exc
        # The password is verified, and the new one written, on the row read under
        # its lock in this transaction itself, outside the queue's savepoint
        # (FLEET-AUTH-SESSION-STANDARD §1.2): a reset that committed before the
        # queue let this change through is what it judges, and none can commit
        # before the write.
        user = (
            await UserCRUD.get_by_id_for_update(db, queued.id)
            if queued is not None
            else None
        )
        if user is None:
            raise ValueError("User not found")

        # A locked or inactive account is refused as a wrong password is, after
        # one bcrypt check, as sign-in refuses it: the answer says nothing more.
        if user.is_locked or not user.is_active:
            await self.verify_password_threaded(
                current_password, self._FAKE_PASSWORD_HASH
            )
            logger.warning(
                "Password change refused for locked or inactive account",
                extra={
                    "event": "auth.password_change.refused",
                    "locked_until": str(user.locked_until),
                    "is_active": user.is_active,
                    "username": user.username,
                    "user_id": str(user.id),
                },
            )
            raise ValueError("Current password is incorrect")

        if not await self.verify_password_threaded(
            current_password, user.password_hash
        ):
            security_settings = await SettingsCoreService.get_security_settings(db)
            max_attempts = await self._count_failure(db, user, security_settings)
            logger.warning(
                "Password change with wrong current password",
                extra={
                    "event": "auth.password_change.bad_password",
                    "attempt": user.failed_login_attempts,
                    "max_attempts": max_attempts,
                    "username": user.username,
                    "user_id": str(user.id),
                },
            )
            raise ValueError("Current password is incorrect")

        # The right password resets the count, as a successful sign-in does.
        user.failed_login_attempts = 0
        user.locked_until = None

        # Hash new password
        user.password_hash = await self.hash_password_threaded(new_password)
        user.password_changed_at = utc_now()
        # Every device cookie the account had stops being trusted.
        user.devices_valid_after = user.password_changed_at
        user.must_change_password = False

        # Security: Invalidate all sessions to prevent session hijacking
        # If attacker had stolen a session, they can no longer use it after password change
        session_count = await self.logout_all_sessions(db, user.id, actor_id=user.id)
        logger.info(
            "Invalidated sessions for user due to password change",
            extra={
                "username": user.username,
                "user_id": str(user.id),
                "session_count": session_count,
            },
        )
        # A token minted from a stolen session must not outlive it either.
        await ApiTokenCoreService.revoke_all_for_user(
            db, user.id, "password_changed", actor_id=user.id
        )

        logger.info(
            "Password changed",
            extra={
                "event": "auth.password_changed",
                "username": user.username,
                "user_id": str(user.id),
            },
        )

        return True

    @spanned()
    async def reset_password(
        self,
        db: AsyncSession,
        user_id: UUID,
        new_password: str,
        force_change: bool = True,
        *,
        actor_id: UUID,
    ) -> None:
        """
        Reset user password (admin function).

        Args:
            db: Database session
            user_id: The user whose password to reset. Taking the id rather than
                the ORM row keeps the row below the seam — see
                `luxarch --playbook view-seam`.
            new_password: New password
            force_change: Whether to force user to change password on next login
            actor_id: Who asks

        Raises:
            AuthorizationException: The actor is not an active admin.
            ValidationException: The new password does not meet the policy.
            UserNotFoundException: If the user no longer exists
        """
        await require_active_admin(db, actor_id)

        # Validate new password complexity
        valid, error_message = await self.validate_password_complexity(db, new_password)
        if not valid:
            raise ValidationException(error_message)

        # Locked before the session purge, so a sign-in with the old password
        # waits for this reset and is then checked against the new hash.
        user = await UserCRUD.get_by_id_for_update(db, user_id)
        if user is None:
            raise UserNotFoundException(user_id)

        password_hash = await self.hash_password_threaded(new_password)
        # A reset answers a compromised account: its sessions and API tokens
        # stop with it. They go before any field is set, so a refusal on the way
        # leaves no changed user behind for the session's commit to write.
        await self.logout_all_sessions(db, user.id, actor_id=actor_id)
        await ApiTokenCoreService.revoke_all_for_user(
            db, user.id, "password_reset", actor_id=actor_id
        )

        user.password_hash = password_hash
        user.password_changed_at = utc_now()
        # Every device cookie the account had stops being trusted.
        user.devices_valid_after = user.password_changed_at
        user.must_change_password = force_change
        user.failed_login_attempts = 0
        user.locked_until = None

        logger.info(
            "Password reset",
            extra={
                "event": "auth.password_reset",
                "username": user.username,
                "user_id": str(user.id),
                "force_change": force_change,
            },
        )
