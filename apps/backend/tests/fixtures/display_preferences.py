"""The display preferences (time zone, date and time format) are the process's own, and
a setting saved in a test, or a server started in one, changes them for every test after
it in that process. Each test puts them back."""

from collections.abc import Iterator

import pytest
from app.core.display_settings import current_display_settings, update_display_settings


@pytest.fixture(autouse=True)
def display_preferences_put_back() -> Iterator[None]:
    before = current_display_settings()
    yield
    update_display_settings(
        timezone=before.timezone,
        date_format=before.date_format,
        time_format=before.time_format,
    )
