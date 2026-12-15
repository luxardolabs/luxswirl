"""An outsider's failed sign-ins on a real username, however many, neither tell
them the username exists nor keep its owner out.

LuxSwirl limits guesses with its own lockout (`security.max_failed_attempts`
failures lock the account for `security.account_lock_duration_minutes`), which
refuses an unknown, a locked and a wrong login alike and which an admin's reset
or unlock ends. An outsider who waits out each lock keeps guessing: at the
defaults, 100 failures fit in about 10 hours. The admin bootstrap's own account
lockout is never reached, so a real account still costs one password check as
an unknown one does, and the owner's right password still signs in from a
browser that holds no device cookie.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.services.core import admin_bootstrap_core_service as core_module
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.user_core_service import UserCoreService
from fixtures.factories import make_user
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "TestPass123!"
NEW_PASSWORD = "NewPass456!xyz"
OUTSIDER = "198.51.100.9"
OWNER = "203.0.113.20"


@pytest.fixture(autouse=True)
def fresh_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_module, "_sign_in_counts", {})
    monkeypatch.setattr(core_module, "_sign_in_failures", {})


async def _guess(db: AsyncSession, username: str, password: str, client: str) -> Any:
    return await AuthCoreService().authenticate_user(
        db, username, password, client=client, device=None
    )


async def _fail(db: AsyncSession, user: Any, failures: int) -> None:
    """`failures` wrong guesses from the outsider, each lock LuxSwirl sets let
    run out before the next (what waiting out the lock does)."""
    for _ in range(failures):
        user.failed_login_attempts = 0
        user.locked_until = None
        await db.flush()
        assert await _guess(db, user.username, "wrong-guess", OUTSIDER) is None
    user.failed_login_attempts = 0
    user.locked_until = None
    await db.flush()


def _count_hash_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_core = core_module._verified
    real_auth = AuthCoreService.verify_password_threaded

    async def core_spy(password: str, stored: str) -> bool:
        calls.append("core")
        return await real_core(password, stored)

    async def auth_spy(password: str, stored: str) -> bool:
        calls.append("auth")
        return await real_auth(password, stored)

    monkeypatch.setattr(core_module, "_verified", core_spy)
    monkeypatch.setattr(
        AuthCoreService, "verify_password_threaded", staticmethod(auth_spy)
    )
    return calls


async def _checks_for(db: AsyncSession, calls: list[str], username: str) -> int:
    calls.clear()
    await _guess(db, username, "wrong-guess", OUTSIDER)
    return len(calls)


async def test_a_wrong_password_and_an_unknown_user_cost_one_check_each(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.add(make_user(username="fresh-account"))
    await db.flush()
    calls = _count_hash_checks(monkeypatch)

    assert await _checks_for(db, calls, "fresh-account") == 1
    assert await _checks_for(db, calls, "no-such-user") == 1


async def test_a_real_account_past_100_failures_still_costs_one_check(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = make_user(username="much-guessed")
    db.add(user)
    await db.flush()
    await _fail(db, user, 100)
    calls = _count_hash_checks(monkeypatch)

    assert await _checks_for(db, calls, "much-guessed") == 1
    assert await _checks_for(db, calls, "no-such-user") == 1


@pytest.mark.parametrize("reset", [False, True])
async def test_the_owner_signs_in_after_100_outsider_failures(
    db: AsyncSession, reset: bool
) -> None:
    user = make_user(username=f"owner-{reset}")
    db.add(user)
    await db.flush()
    await _fail(db, user, 100)
    password = PASSWORD
    if reset:
        await AuthCoreService().reset_password(db, user.id, NEW_PASSWORD, False)
        await db.flush()
        password = NEW_PASSWORD

    assert await _guess(db, user.username, password, OWNER) is not None


async def test_a_reset_then_an_unlock_lets_the_owner_in(db: AsyncSession) -> None:
    user = make_user(username="reset-then-unlock")
    db.add(user)
    await db.flush()
    await _fail(db, user, 99)
    await AuthCoreService().reset_password(db, user.id, NEW_PASSWORD, False)
    await db.flush()
    await UserCoreService().unlock_user(db, user.id)
    await db.flush()

    assert await _guess(db, user.username, NEW_PASSWORD, OWNER) is not None
