"""SERVER__DEFAULT_RETENTION_DAYS decides how long a new install keeps check
results: the TimescaleDB policy and the `database.retention_days` setting start at
it together. Where an older release left them apart, the setting becomes what the
policy says; a start never moves the policy."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.crud.timescale_crud import TimescaleCRUD
from app.db.database import AsyncSessionLocal, engine, init_timescale
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.timescale_core_service import TimescaleCoreService
from sqlalchemy import text

pytestmark = pytest.mark.integration

KEY = "database.retention_days"
AGGREGATES = ("check_results_5min", "check_results_hourly", "check_results_daily")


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
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.apply_retention_settings(db)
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


async def _older_install(days: int, shown: int = 90) -> None:
    """As an older release left it: the policy from the variable, the setting the
    fixed 90 whatever the variable said."""
    await _start()
    async with AsyncSessionLocal() as db:
        await TimescaleCoreService.update_retention_policy(db, "check_results", days)
        await SettingsCoreService.update_setting(db, KEY, shown)
        await db.commit()


# Under the setting's range too: the older release's variable took 1 to 6.
@pytest.mark.parametrize("days", [90, 14, 30, 365, 3650, 5, 1])
async def test_a_start_shows_the_days_an_older_install_keeps(
    days: int, caplog: pytest.LogCaptureFixture
) -> None:
    await _older_install(days)

    with caplog.at_level(logging.INFO, logger="luxswirl.services.settings"):
        await _start()
        await _start()

    unit = "day" if days == 1 else "days"
    assert await _policy_and_setting() == (f"{days} {unit}", days)
    said = [
        r for r in caplog.records if "the days the database keeps" in r.getMessage()
    ]
    assert len(said) == (0 if days == 90 else 1)


async def test_a_reset_after_that_returns_to_the_environments_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.server, "default_retention_days", 14)
    await _older_install(30)
    await _start()
    assert await _policy_and_setting() == ("30 days", 30)

    # A reset is the operator's own act: it brings both to the environment's.
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.reset_setting(db, KEY)
        await db.commit()
    assert await _policy_and_setting() == ("14 days", 14)


async def test_a_start_changes_neither_where_the_setting_is_not_the_old_default() -> (
    None
):
    await _older_install(30, shown=60)

    await _start()

    assert await _policy_and_setting() == ("30 days", 60)


@pytest.mark.parametrize("saved", [90, 45])
async def test_a_saved_value_stays_over_the_next_start(
    monkeypatch: pytest.MonkeyPatch, saved: int
) -> None:
    """90 chosen where the environment says 14: chosen, not left over."""
    monkeypatch.setattr(settings.server, "default_retention_days", 14)
    await _start()
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.set_setting(db, KEY, saved)
        await db.commit()

    await _start()

    assert await _policy_and_setting() == (f"{saved} days", saved)


async def test_no_policy_leaves_the_setting() -> None:
    await _start()
    async with AsyncSessionLocal() as db:
        await TimescaleCRUD.remove_retention_policy(db, "check_results")
        await SettingsCoreService.apply_retention_settings(db)
        assert await SettingsCoreService.get_setting(db, KEY, 0) == 90


@pytest.mark.parametrize("stored", ['"400"', "null", "[400]", "true"])
@pytest.mark.parametrize(
    "key",
    [
        "database.hourly_aggregate_retention_days",
        "database.artifacts_retention_days",
    ],
)
async def test_a_days_setting_that_holds_no_number_does_not_undo_the_start(
    key: str, stored: str
) -> None:
    """A row written outside the app: its policy stays, and the rest is applied."""
    await _older_install(30)
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE settings SET value = CAST(:v AS json) WHERE key = :k"),
            {"v": stored, "k": key},
        )
        await db.commit()
        policies = dict(await TimescaleCRUD.get_retention_policies(db))

    await _start()

    assert await _policy_and_setting() == ("30 days", 30)
    async with AsyncSessionLocal() as db:
        after = dict(await TimescaleCRUD.get_retention_policies(db))
    assert after == policies


@pytest.mark.parametrize(
    ("key", "days"),
    [(KEY, 7), (KEY, 365), ("database.compress_after_days", 14)],
)
async def test_a_start_after_a_changed_setting_reports_no_failed_step(
    key: str, days: int, caplog: pytest.LogCaptureFixture
) -> None:
    """The refresh policies fitted to the retention are there: none is added."""
    await _start()
    async with AsyncSessionLocal() as db:
        await SettingsCoreService.set_setting(db, key, days)
        await db.commit()
        before = [
            await TimescaleCRUD.get_refresh_policy(db, name) for name in AGGREGATES
        ]

    with caplog.at_level(logging.WARNING, logger="luxswirl.database"):
        await init_timescale(engine)

    assert [
        getattr(r, "step", r.getMessage())
        for r in caplog.records
        if r.levelno >= logging.WARNING
    ] == []
    async with AsyncSessionLocal() as db:
        after = [
            await TimescaleCRUD.get_refresh_policy(db, name) for name in AGGREGATES
        ]
        # As the suite's other tests find it.
        await SettingsCoreService.set_setting(db, key, 90 if key == KEY else 7)
        await db.commit()
    assert after == before
    assert None not in after


async def test_a_start_adds_a_refresh_policy_an_aggregate_lacks() -> None:
    await _start()
    async with AsyncSessionLocal() as db:
        for name in AGGREGATES:
            await db.execute(
                text("SELECT remove_continuous_aggregate_policy(CAST(:r AS regclass))"),
                {"r": name},
            )
        await db.commit()

    await init_timescale(engine)

    async with AsyncSessionLocal() as db:
        for name in AGGREGATES:
            assert await TimescaleCRUD.get_refresh_policy(db, name) is not None
