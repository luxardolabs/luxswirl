"""A password is hashed and checked in its NFKC form, so one password typed or
pasted in another Unicode spelling signs in as the one set, a hash of a
password as its user typed it still matches, and the policy judges the form
that is hashed.
"""

from __future__ import annotations

import unicodedata

import bcrypt
import pytest
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.password_core_service import PasswordCoreService
from fixtures.factories import make_user
from sqlalchemy.ext.asyncio import AsyncSession

NFC = unicodedata.normalize("NFC", "Pässwörd123A!")
NFD = unicodedata.normalize("NFD", NFC)


def test_the_two_spellings_differ() -> None:
    assert NFC != NFD


def test_a_password_set_in_nfc_matches_when_typed_in_nfd() -> None:
    stored = PasswordCoreService.hash_password(NFC)
    assert PasswordCoreService.verify_password(NFD, stored)
    assert PasswordCoreService.verify_password(NFC, stored)


def test_full_width_digits_match_the_ascii_ones() -> None:
    stored = PasswordCoreService.hash_password("Secret１２３A!")
    assert PasswordCoreService.verify_password("Secret123A!", stored)


def test_a_hash_of_the_password_as_typed_still_matches() -> None:
    # A stored hash of the NFD spelling itself, as its user typed it.
    stored = bcrypt.hashpw(NFD.encode(), bcrypt.gensalt(rounds=4)).decode()
    assert PasswordCoreService.verify_password(NFD, stored)


def test_a_wrong_password_is_still_refused() -> None:
    stored = PasswordCoreService.hash_password(NFC)
    assert not PasswordCoreService.verify_password("Passwurd123A!", stored)


@pytest.mark.integration
async def test_the_policy_judges_the_length_of_the_form_that_is_hashed(
    db: AsyncSession,
) -> None:
    # U+FDFA is 3 bytes in UTF-8 and 18 characters (33 bytes) in NFKC: three of
    # them are 9 bytes as typed, 99 as hashed, past bcrypt's 72.
    typed = "Aa1!" + "ﷺ" * 3
    assert len(typed.encode()) <= 72
    valid, message = await PasswordCoreService.validate_password_complexity(db, typed)
    assert not valid
    assert "at most 72 bytes" in message


@pytest.mark.integration
async def test_a_user_signs_in_with_the_nfd_spelling(db: AsyncSession) -> None:
    user = make_user(
        username="nfd-signer", password_hash=PasswordCoreService.hash_password(NFC)
    )
    db.add(user)
    await db.flush()
    signed_in = await AuthCoreService().authenticate_user(db, "nfd-signer", NFD)
    assert signed_in is not None
