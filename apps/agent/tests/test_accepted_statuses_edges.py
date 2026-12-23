"""The edges of what an agent accepts: classes, odd codes, and both rules at once."""

from __future__ import annotations

from typing import Any

import pytest
import test_accepted_statuses as base

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("check_type", ["http", "json"])
@pytest.mark.parametrize(
    ("fields", "status", "passes"),
    [
        ({"accepted_statuses": ["2xx", "401"]}, 401, True),
        # codes outside the classes, as some sites answer
        ({"accepted_statuses": ["5xx"]}, 999, False),
        ({"accepted_statuses": ["2xx"]}, 299, True),
        ({"accepted_statuses": ["200", "4xx"]}, 200, True),
        # both stored: what an earlier release's edit leaves
        ({"accepted_statuses": ["200", "401"], "expected_status": 204}, 401, True),
        ({"expected_status": None}, 200, True),
    ],
)
async def test_edges(
    monkeypatch: pytest.MonkeyPatch,
    check_type: str,
    fields: dict[str, Any],
    status: int,
    passes: bool,
) -> None:
    result = await base._run(monkeypatch, check_type, status, **fields)
    assert result["success"] is passes, result
