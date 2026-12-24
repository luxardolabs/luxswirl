"""SERVER__DEFAULT_RETENTION_DAYS decides how long a new install keeps check
results: the TimescaleDB policy and the `database.retention_days` setting start at
it together. On an install that has both, a start changes neither."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import AsyncSessionLocal, engine, init_timescale
from app.services.core.settings_core_service import SettingsCoreService

pytestmark = pytest.mark.integration

KEY = "database.retention_days"


@pytest_asyncio.fixture(autouse=True)
async def _no_policy_yet(real_commits: None) -> AsyncIterator[None]:
    """As on a new database; the suite's own policy is put back after."""
    async with AsyncSessionLocal() as db:
        await TimescaleCRUD.remove_retention_policy(db, "check_results")
        await db.commit()
    yield
    async with AsyncSessionLocal() as db:
        await TimescaleCRUD.remove_retention_policy(db, "check_results")
        await TimescaleCRUD.add_retention_policy(db, "check_results", 90)
        await db.commit()


async def _start() -> None:
    """What a server start does about retention, in its order."""
    await init_timescale(engine)
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.ensure_default_settings(db)
        await db.commit()


async def _policy_and_setting() -> tuple[str, int]:
    async with AsyncSessionLocal() as db:
        policies = dict(await TimescaleCRUD.get_retention_policies(db))
        shown = await SettingsCoreService.get_setting(db, KEY, 0)
    return policies["check_results"], shown


@pytest.mark.parametrize(
    ("variable", "kept"),
    [(90, 90), (30, 30), (365, 365), (3650, 3650), (7, 7), (6, 7), (1, 7)],
)
async def test_a_new_install_keeps_and_shows_the_same_days(
    monkeypatch: pytest.MonkeyPatch, variable: int, kept: int
) -> None:
    monkeypatch.setattr(settings.server, "default_retention_days", variable)

    await _start()

    assert await _policy_and_setting() == (f"{kept} days", kept)


async def test_a_reset_returns_to_the_days_the_install_started_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.server, "default_retention_days", 365)
    await _start()

    async with AsyncSessionLocal() as db:
        await SettingsCoreService.set_setting(db, KEY, 30)
        await SettingsCoreService.reset_setting(db, KEY)
        await db.commit()

    assert await _policy_and_setting() == ("365 days", 365)


async def test_a_start_changes_neither_on_an_install_that_has_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.server, "default_retention_days", 30)
    await _start()
    async with AsyncSessionLocal() as db:
        # Apart, as an older release left an install that set the variable.
        await SettingsCoreService.update_setting(db, KEY, 90)
        await db.commit()

    monkeypatch.setattr(settings.server, "default_retention_days", 14)
    await _start()

    assert await _policy_and_setting() == ("30 days", 90)
    # A reset is the operator's own act: it brings both to the environment's.
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.reset_setting(db, KEY)
        await db.commit()
    assert await _policy_and_setting() == ("14 days", 14)
