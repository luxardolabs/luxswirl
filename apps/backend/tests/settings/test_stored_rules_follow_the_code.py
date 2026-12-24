"""A start gives a stored setting the rule, type and default the code has now.

They are copied into the setting's row when it is first seeded, so without this an
install would keep the limits of the release that seeded it. Its value is never
changed: one the new rule refuses stays, and reads as it did.
"""

from __future__ import annotations

import logging

import pytest
from app.core.default_settings import DEFAULT_SETTINGS
from app.core.exceptions import ValidationException
from app.crud.setting_crud import SettingCRUD
from app.models.setting_model import Setting
from app.services.core.settings_core_service import SettingsCoreService
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

INTERVAL = "check.default_interval"
LOGIN_LIMIT = "security.login_rate_limit"


async def _row(db: AsyncSession, key: str) -> Setting:
    row = await SettingCRUD.get_by_key(db, key)
    assert row is not None
    return row


def _in_code(key: str) -> dict:
    (entry,) = [e for e in DEFAULT_SETTINGS if e["key"] == key]
    return entry


async def test_a_row_seeded_under_an_old_rule_takes_the_new_one(
    db: AsyncSession,
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    row = await _row(db, INTERVAL)
    row.value = {"value": 5, "type": "string"}
    row.default_value = {"value": 7, "type": "string"}
    row.validation = {"min": 1, "max": 9}
    await SettingCRUD.save_setting(db, row)
    code = _in_code(INTERVAL)
    assert code["validation"]["min"] > 5, "control: the stored value is outside it"

    await SettingsCoreService.ensure_default_settings(db)

    row = await _row(db, INTERVAL)
    assert row.validation == code["validation"]
    assert row.value == {"value": 5, "type": "int"}
    assert row.default_value == {"value": code["value"], "type": "int"}
    assert await SettingsCoreService.get_setting(db, INTERVAL) == 5
    with pytest.raises(ValidationException, match="less than minimum"):
        await SettingsCoreService.set_setting(db, INTERVAL, 6)
    await SettingsCoreService.set_setting(db, INTERVAL, 60)


async def test_a_rate_limits_default_stays_the_environments(db: AsyncSession) -> None:
    """`load_rate_limits` moves a value still at its default to the environment's
    limit: with the code's default put back first, an operator's own choice of
    the code's limit would read as never chosen."""
    await SettingsCoreService.ensure_default_settings(db)
    row = await _row(db, LOGIN_LIMIT)
    row.default_value = {"value": "3/minute", "type": "string"}
    await SettingCRUD.save_setting(db, row)

    await SettingsCoreService.ensure_default_settings(db)

    assert (await _row(db, LOGIN_LIMIT)).default_value["value"] == "3/minute"


async def test_a_start_with_nothing_new_writes_nothing(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, INTERVAL, 90)

    with caplog.at_level(logging.INFO):
        await SettingsCoreService.ensure_default_settings(db)

    said = [r.getMessage() for r in caplog.records]
    assert "Default settings ensured" in said, "control"
    assert "Refreshed a setting's rule, type and default" not in said
    assert await SettingsCoreService.get_setting(db, INTERVAL) == 90
