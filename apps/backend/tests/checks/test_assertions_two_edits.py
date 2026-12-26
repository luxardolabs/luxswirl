"""Two edits of one check at once leave a check an agent can judge."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from checks.test_synthetic_import_beside_edits import (
    _failure,
    _import,
    _pause_get_as_stored,
)
from fixtures.factories import make_agent, make_check

pytestmark = pytest.mark.integration
ENTRY = {"on": "body", "op": "contains", "value": "Welcome"}
TARGET = "https://127.0.0.1/"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"assertions": [ENTRY]}, {"keep_failed_answer": True}),
        ({"assertions": [ENTRY]}, {"http_method": "HEAD"}),
        ({"http_method": "HEAD"}, {"assertions": [ENTRY]}),
        ({"check_type": "json", "json_path": "a"}, {"assertions": [ENTRY]}),
    ],
)
@pytest.mark.parametrize("by_import", [False, True])
async def test_two_edits(
    worker_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any],
    second: dict[str, Any],
    by_import: bool,
) -> None:
    async with worker_db() as s:
        agent = make_agent(features=list(AGENT_FEATURES))
        s.add(agent)
        await s.flush()
        check = make_check(
            agent_id=agent.id, display_name="c", check_type="http", target=TARGET
        )
        s.add(check)
        await s.commit()
        agent_id, check_id = agent.id, check.id

    async def edit(change: dict[str, Any]) -> str:
        async with worker_db() as s:
            try:
                await CheckCoreService.update_check(
                    s, check_id, CheckUpdate(**change), actor_is_admin=False
                )
                await s.commit()
                return "edited"
            except Exception as e:
                await s.rollback()
                return _failure(e)

    holding, release = _pause_get_as_stored(monkeypatch, check_id)
    one = asyncio.create_task(edit(first))
    await asyncio.wait_for(holding.wait(), 10)
    if by_import:
        entry = {"name": "c", "check_type": "http", "target": TARGET, **second}
        two: Any = asyncio.create_task(_import(worker_db, agent_id, [entry]))
    else:
        two = asyncio.create_task(edit(second))
    await asyncio.sleep(0.7)
    release.set()
    done = await asyncio.wait_for(asyncio.gather(one, two), 25)
    async with worker_db() as s:
        stored = await s.get(Check, check_id)
        config = stored.check_config or {}
        assert done[0] == "edited"
        assert not (config.get("assertions") and config.get("http_method") == "HEAD")
        assert not (config.get("assertions") and stored.check_type != "http")
        if "keep_failed_answer" in second and "edited" in str(done[1]):
            assert config == {"assertions": [ENTRY], "keep_failed_answer": True}
