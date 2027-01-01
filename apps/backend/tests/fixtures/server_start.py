"""The server under test has run for long, unless a test says when it began: a silence is
told only once the server was there to hear for as long as it lasts."""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.core import server_start
from app.core.datetime_utils import utc_now


@pytest.fixture(autouse=True)
def server_started_long_ago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_start, "STARTED_AT", utc_now() - timedelta(days=365))
