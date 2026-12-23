"""A display setting (timezone, date or time format) changes what is shown only once
its change is committed: the preferences live in process memory, which no rollback
undoes."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.display_settings import current_display_settings, update_display_settings
from app.services.core.settings_core_service import SettingsCoreService
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def seeded(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Default settings stored; the preferences in effect put back afterwards."""
    before = current_display_settings()
    update_display_settings(timezone="UTC", date_format="long", time_format="12h")
    await SettingsCoreService.ensure_default_settings(db)
    yield db
    update_display_settings(
        timezone=before.timezone,
        date_format=before.date_format,
        time_format=before.time_format,
    )


@pytest.mark.parametrize(
    ("key", "value", "preference", "was"),
    [
        ("general.timezone", "Asia/Tokyo", "timezone", "UTC"),
        ("general.date_format", "iso", "date_format", "long"),
        ("general.time_format", "24h", "time_format", "12h"),
    ],
)
async def test_a_set_takes_effect_at_its_commit_not_before(
    seeded: AsyncSession, key: str, value: str, preference: str, was: str
) -> None:
    await SettingsCoreService.set_setting(seeded, key, value)
    assert getattr(current_display_settings(), preference) == was

    await seeded.commit()

    assert getattr(current_display_settings(), preference) == value


async def test_a_set_that_is_rolled_back_leaves_what_is_shown_as_it_was(
    seeded: AsyncSession,
) -> None:
    await SettingsCoreService.set_setting(seeded, "general.timezone", "Asia/Tokyo")
    await seeded.rollback()
    await seeded.commit()

    assert current_display_settings().timezone == "UTC"


async def test_a_reset_that_is_rolled_back_leaves_what_is_shown_as_it_was(
    seeded: AsyncSession,
) -> None:
    await SettingsCoreService.set_setting(seeded, "general.timezone", "Asia/Tokyo")
    await seeded.commit()

    await SettingsCoreService.reset_setting(seeded, "general.timezone")
    await seeded.rollback()

    assert current_display_settings().timezone == "Asia/Tokyo"
