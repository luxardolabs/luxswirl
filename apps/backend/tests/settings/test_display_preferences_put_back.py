"""What one test sets of the display preferences, which the process holds, is not what
the next one reads (`fixtures.display_preferences`)."""

import pytest
from app.core.display_settings import (
    DisplaySettings,
    current_display_settings,
    update_display_settings,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("zone", ["Asia/Tokyo", "UTC"])
def test_each_test_begins_with_the_defaults(zone: str) -> None:
    assert current_display_settings() == DisplaySettings()
    update_display_settings(timezone=zone)
