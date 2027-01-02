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
from app.core.telemetry import spanned
from app.schemas.setting_schema import PASSWORD_SPECIAL_CHARACTERS
from app.services.core.settings_core_service import SettingsCoreService

# Unicode's Default_Ignorable_Code_Point property (DerivedCoreProperties.txt,
# Unicode 16.0), as inclusive ranges: code points a renderer draws nothing for
# when it cannot show them. Beside the format characters it holds the soft
# hyphen, the variation selectors (U+FE00-FE0F, U+E0100-E01EF), the combining
# grapheme joiner U+034F, the Khmer inherent vowels, the Mongolian free
# variation selectors, the Hangul fillers and the code points reserved for
# more of these (U+2065, U+FFF0-FFF8, the rest of U+E0000-E0FFF).
_DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
# Categories that draw nothing: format, control, unassigned, and the space and
# separator categories.
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Cc", "Cn", "Zs", "Zl", "Zp"})
# The empty braille pattern: a symbol (So), not ignorable, that draws blank.
_BRAILLE_BLANK = "\u2800"


def _draws_nothing(c: str) -> bool:
    """Whether the character `c` draws nothing on its own. A combining mark
    outside the ignorable set (an accent, a Thai or Devanagari vowel sign)
    draws on its letter, so it is not counted here."""
    code = ord(c)
    return (
        c.isspace()
        or c == _BRAILLE_BLANK
        or unicodedata.category(c) in _INVISIBLE_CATEGORIES
        or any(low <= code <= high for low, high in _DEFAULT_IGNORABLE)
    )


def normalized_password(password: str) -> str:
    """The form a password is hashed and judged in: NFC, so one password typed
    or pasted decomposed (macOS and some password managers send NFD) signs in as
    the one set. Not NFKC: it folds compatibility characters into others (a
    Roman numeral into letters, a ligature into its letters). NFC can still
    lengthen a few characters (one excluded from composition decomposes, as
    U+1D160 does into three), so the length rule counts the shorter of the
    two forms."""
    return unicodedata.normalize("NFC", password)


def _has_visible_character(password: str) -> bool:
    """Whether `password` holds at least one character that draws something."""
    return not all(_draws_nothing(c) for c in password)


class PasswordCoreService:
    """Hashing (bcrypt, off the event loop where it matters) and the stored
    password policy every path that sets a password is held to."""

    PASSWORD_BCRYPT_ROUNDS = 12

    @staticmethod
    @spanned()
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

        # Every rule below judges what is hashed: the normalised form. The
        # length rule counts the shorter of it and the form typed, so neither
        # spelling of a short password meets the minimum.
        typed_length = len(password)
        password = normalized_password(password)

        # Whatever the stored policy allows, a password that shows nothing
        # (whitespace, zero-width or filler characters alone) is no password.
        if not _has_visible_character(password):
            return False, "Password cannot be blank or whitespace only"

        policy = await SettingsCoreService.get_password_policy(db)

        min_length = policy.min_password_length
        if min(typed_length, len(password)) < min_length:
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
        Hash password using bcrypt, in its normalised form.

        Args:
            password: Plain text password

        Returns:
            Bcrypt hash as string
        """
        salt = bcrypt.gensalt(rounds=PasswordCoreService.PASSWORD_BCRYPT_ROUNDS)
        password_bytes = normalized_password(password).encode("utf-8")
        hashed = bcrypt.hashpw(password_bytes, salt)
        return hashed.decode("utf-8")

    @staticmethod
    def verify_password(password: str, password_hash: str) -> bool:
        """
        Verify password against bcrypt hash.

        The normalised form is checked first, as `hash_password` hashes it; a
        password whose normalised form differs is then checked as typed too,
        for a stored hash of the password as its user typed it. A password the
        same in every form (all ASCII) is checked once.

        Args:
            password: Plain text password
            password_hash: Bcrypt hash to verify against

        Returns:
            True if password matches hash
        """
        normalized = normalized_password(password)
        if bcrypt_matches(normalized, password_hash):
            return True
        return normalized != password and bcrypt_matches(password, password_hash)

    @staticmethod
    @spanned()
    async def hash_password_threaded(password: str) -> str:
        """`hash_password` on a worker thread.

        A bcrypt hash takes a fifth of a second, and the server is one process:
        on the event loop every other request (agent reports, heartbeats, the UI)
        would wait it out. bcrypt releases the GIL, so the thread runs alongside.
        """
        return await asyncio.to_thread(PasswordCoreService.hash_password, password)

    @staticmethod
    @spanned()
    async def verify_password_threaded(password: str, password_hash: str) -> bool:
        """`verify_password` on a worker thread (see `hash_password_threaded`)."""
        return await asyncio.to_thread(
            PasswordCoreService.verify_password, password, password_hash
        )
