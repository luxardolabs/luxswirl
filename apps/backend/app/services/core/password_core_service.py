"""Password hashing and the password policy.

Split from AuthCoreService so the admin bootstrap, which hashes and judges the
passwords it sets, does not import the service that signs users in (and calls
the bootstrap's own sign-in).
"""

import asyncio
import unicodedata

import bcrypt
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.bcrypt_secret import MAX_SECRET_BYTES, bcrypt_matches
from app.core.common_passwords import is_common_password
from app.core.storable_text import storable_text
from app.schemas.setting_schema import PASSWORD_SPECIAL_CHARACTERS
from app.services.core.settings_core_service import SettingsCoreService

# Unicode categories that draw nothing: format (U+200B, U+FEFF, U+2060),
# control, and the space and separator categories.
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Cc", "Zs", "Zl", "Zp"})
# Letters and symbols that render as blank space: the Hangul fillers and the
# empty braille pattern.
_BLANK_LOOKING = frozenset({"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"})


def _has_visible_character(password: str) -> bool:
    """Whether `password` holds at least one character that draws something."""
    return any(
        not c.isspace()
        and c not in _BLANK_LOOKING
        and unicodedata.category(c) not in _INVISIBLE_CATEGORIES
        for c in password
    )


class PasswordCoreService:
    """Hashing (bcrypt, off the event loop where it matters) and the stored
    password policy every path that sets a password is held to."""

    PASSWORD_BCRYPT_ROUNDS = 12

    @staticmethod
    async def validate_password_complexity(
        db: AsyncSession, password: str
    ) -> tuple[bool, str]:
        """
        Validate a password against the stored password policy
        (`SettingsCoreService.get_password_policy`).

        Args:
            db: Database session
            password: Plain text password to validate

        Returns:
            Tuple of (is_valid, error_message)
            - is_valid: True if password meets all requirements
            - error_message: Empty string if valid, error description if invalid

        Example:
            >>> valid, error = await PasswordCoreService.validate_password_complexity(db, "Pass123!")
            >>> if not valid:
            >>>     raise ValueError(error)
        """
        # Before any rule: bcrypt stops at a NUL (so "Ab1\0Ab1\0Ab1" would be
        # hashed as "Ab1" and pass every rule below), and UTF-8 cannot encode a
        # lone surrogate. Every path that sets a password comes through here.
        if not storable_text(password):
            return False, "Password contains a character that cannot be stored"

        # Whatever the stored policy allows, a password that shows nothing
        # (whitespace, zero-width or filler characters alone) is no password.
        if not _has_visible_character(password):
            return False, "Password cannot be blank or whitespace only"

        policy = await SettingsCoreService.get_password_policy(db)

        min_length = policy.min_password_length
        if len(password) < min_length:
            return False, f"Password must be at least {min_length} characters long"

        password_bytes = password.encode()

        # bcrypt hashes at most 72 bytes; a longer password is refused rather
        # than cut short (a character outside ASCII takes more than one byte).
        if len(password_bytes) > MAX_SECRET_BYTES:
            return (
                False,
                f"Password must be at most {MAX_SECRET_BYTES} bytes "
                "(fewer characters if it uses accented or non-Latin letters)",
            )

        if policy.require_uppercase and not any(c.isupper() for c in password):
            return False, "Password must contain at least one uppercase letter"

        if policy.require_lowercase and not any(c.islower() for c in password):
            return False, "Password must contain at least one lowercase letter"

        if policy.require_number and not any(c.isdigit() for c in password):
            return False, "Password must contain at least one digit"

        if policy.require_special_char and not any(
            c in PASSWORD_SPECIAL_CHARACTERS for c in password
        ):
            return (
                False,
                "Password must contain at least one special character "
                f"({PASSWORD_SPECIAL_CHARACTERS})",
            )

        if policy.check_common_passwords and is_common_password(password):
            return False, "Password is too common. Please choose a stronger password"

        return True, ""

    @staticmethod
    def hash_password(password: str) -> str:
        """
        Hash password using bcrypt.

        Args:
            password: Plain text password

        Returns:
            Bcrypt hash as string
        """
        salt = bcrypt.gensalt(rounds=PasswordCoreService.PASSWORD_BCRYPT_ROUNDS)
        password_bytes = password.encode("utf-8")
        hashed = bcrypt.hashpw(password_bytes, salt)
        return hashed.decode("utf-8")

    @staticmethod
    def verify_password(password: str, password_hash: str) -> bool:
        """
        Verify password against bcrypt hash.

        Args:
            password: Plain text password
            password_hash: Bcrypt hash to verify against

        Returns:
            True if password matches hash
        """
        return bcrypt_matches(password, password_hash)

    @staticmethod
    async def hash_password_threaded(password: str) -> str:
        """`hash_password` on a worker thread.

        A bcrypt hash takes a fifth of a second, and the server is one process:
        on the event loop every other request (agent reports, heartbeats, the UI)
        would wait it out. bcrypt releases the GIL, so the thread runs alongside.
        """
        return await asyncio.to_thread(PasswordCoreService.hash_password, password)

    @staticmethod
    async def verify_password_threaded(password: str, password_hash: str) -> bool:
        """`verify_password` on a worker thread (see `hash_password_threaded`)."""
        return await asyncio.to_thread(
            PasswordCoreService.verify_password, password, password_hash
        )
