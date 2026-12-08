"""A wrong guess costs the same for a real username as for an unknown one.

The sign-in checks the password through the bootstrap's sign_in, whose throttle
is keyed on a real account and reached only for one: a delay it added would be
heard on real usernames alone. With the lockout at its allowed maximum (ten
failures), the guesses before the lock must all cost one bcrypt check, whoever
the username names.
"""

from __future__ import annotations

import time

import pytest
from app.services.core import admin_bootstrap_core_service as bootstrap
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _timed(db: AsyncSession, username: str) -> float:
    start = time.monotonic()
    result = await AuthCoreService().authenticate_user(db, username, "wrong-guess")
    assert result is None
    return time.monotonic() - start


async def test_wrong_guess_timing_does_not_tell_real_usernames(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap, "_sign_in_failures", {})
    real = await SettingsCoreService.get_security_settings(db)
    lifted = {**real, "max_failed_attempts": 10}  # the setting's allowed max

    async def _settings(_db: AsyncSession) -> dict:
        return lifted

    monkeypatch.setattr(SettingsCoreService, "get_security_settings", _settings)
    db.add(make_user(username="timing_real_user"))
    await db.flush()

    real_times = [await _timed(db, "timing_real_user") for _ in range(7)]
    unknown_times = [await _timed(db, "timing_nobody_here") for _ in range(7)]

    # Control: the first attempts cost the same for both (one bcrypt check).
    assert abs(real_times[0] - unknown_times[0]) < 0.5, (real_times, unknown_times)
    # Past the throttle's old free attempts: still the same for both.
    gap = real_times[6] - unknown_times[6]
    assert gap < 0.5, (
        f"7th wrong guess: real username {real_times[6]:.2f}s vs unknown "
        f"{unknown_times[6]:.2f}s"
    )
