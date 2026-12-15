"""A password is hashed and checked in its NFC form, so one password typed or
pasted decomposed (NFD) signs in as the one set; a hash of a password as its
user typed it still matches; the policy judges the form that is hashed; and a
change to the same password in another spelling is no change.

NFC folds no character into others (a full-width letter, a ligature, a Roman
numeral stay what they are); the few it lengthens (one excluded from
composition decomposes) leave the length rule counting the shorter of the typed
and the normalised form.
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


def test_a_password_set_in_nfd_matches_when_typed_in_nfc() -> None:
    stored = PasswordCoreService.hash_password(NFD)
    assert PasswordCoreService.verify_password(NFC, stored)


def test_a_hash_of_the_password_as_typed_still_matches() -> None:
    # A stored hash of the NFD spelling itself, as its user typed it.
    stored = bcrypt.hashpw(NFD.encode(), bcrypt.gensalt(rounds=4)).decode()
    assert PasswordCoreService.verify_password(NFD, stored)


def test_compatibility_characters_are_not_folded() -> None:
    stored = PasswordCoreService.hash_password("Secret１２３A!")
    assert not PasswordCoreService.verify_password("Secret123A!", stored)
    assert PasswordCoreService.verify_password("Secret１２３A!", stored)


def test_a_wrong_password_is_still_refused() -> None:
    stored = PasswordCoreService.hash_password(NFC)
    assert not PasswordCoreService.verify_password("Passwurd123A!", stored)


def test_a_lone_surrogate_is_a_wrong_password_not_an_error() -> None:
    stored = PasswordCoreService.hash_password(NFC)
    assert not PasswordCoreService.verify_password("Pass\ud800word1A!", stored)


@pytest.mark.integration
async def test_the_length_rule_counts_the_form_that_is_hashed(
    db: AsyncSession,
) -> None:
    # Seven accented letters and marks typed decomposed are more than 8 code
    # points, 7 as hashed: under the default minimum of 8.
    typed = unicodedata.normalize("NFD", "Äöü1!Éé")
    assert len(typed) >= 8
    valid, message = await PasswordCoreService.validate_password_complexity(db, typed)
    assert not valid
    assert "at least" in message


@pytest.mark.integration
async def test_four_compatibility_characters_are_four_characters(
    db: AsyncSession,
) -> None:
    # NFKC would make these 14 characters with every class; NFC keeps 4.
    valid, _ = await PasswordCoreService.validate_password_complexity(db, "Ⅻⅻ⒇⒇")
    assert not valid


@pytest.mark.integration
async def test_a_user_signs_in_with_the_nfd_spelling(db: AsyncSession) -> None:
    user = make_user(
        username="nfd-signer", password_hash=PasswordCoreService.hash_password(NFC)
    )
    db.add(user)
    await db.flush()
    assert await AuthCoreService().authenticate_user(
        db, "nfd-signer", NFD, client="", device=None
    )


@pytest.mark.integration
async def test_a_change_to_the_same_password_in_another_spelling_is_refused(
    db: AsyncSession,
) -> None:
    """After an admin reset, a forced change typed in the other spelling of the
    admin's password would keep it: it is no new password."""
    user = make_user(
        password_hash=PasswordCoreService.hash_password(NFC),
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    with pytest.raises(ValueError, match="must differ"):
        await AuthCoreService().change_password(db, user.id, NFC, NFD)


def _count_checkpw(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = bcrypt.checkpw

    def counting(password: bytes, hashed: bytes) -> bool:
        calls.append(1)
        return real(password, hashed)

    monkeypatch.setattr(bcrypt, "checkpw", counting)
    return calls


@pytest.mark.integration
@pytest.mark.parametrize(
    "guess", ["Nope", "Nöpe", "Ｎope"], ids=["ascii", "nfc", "wide"]
)
async def test_a_guess_already_in_nfc_costs_one_bcrypt_check(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, guess: str
) -> None:
    user = make_user(username=f"cost-{ord(guess[0])}-{ord(guess[1])}")
    db.add(user)
    await db.flush()
    calls = _count_checkpw(monkeypatch)
    assert (
        await AuthCoreService().authenticate_user(
            db, user.username, guess, client="", device=None
        )
        is None
    )
    assert len(calls) == 1


@pytest.mark.integration
async def test_characters_nfc_lengthens_do_not_meet_the_minimum(
    db: AsyncSession,
) -> None:
    # U+1D160 is excluded from composition: NFC makes it three code points, so
    # these 5 typed characters are 9 as hashed. The minimum of 8 counts 5.
    typed = "Aa1" + "\U0001d160" * 2
    assert len(typed) == 5
    assert len(unicodedata.normalize("NFC", typed)) == 9
    valid, message = await PasswordCoreService.validate_password_complexity(db, typed)
    assert not valid
    assert "at least" in message
