"""An agent withheld a secret for a script is told to load its checks again once the
script no longer reaches it."""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.factories import make_check
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    VALUE,
    caller,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@pytest.mark.parametrize("own", [True, False], ids=["control-its-own", "anothers"])
async def test_the_agent_reloads_once_the_script_is_gone(
    db: AsyncSession, own: bool
) -> None:
    """A distribute script reaches its whole pool, and runs on one agent of it."""
    admin = await caller(db)
    a, b, c = await holder(db, "a"), await holder(db, "b"), await holder(db, "c")
    script = make_check(
        agent_id=c.id,
        check_type="synthetic",
        script_code="async def run_check(page): return {}",
        assignment_mode="distribute",
        agent_selector={"agent_ids": ["a", "b"]},
    )
    db.add(script)
    await db.flush()
    (runner,) = [
        agent
        for agent in (a, b)
        if await AgentAssignmentCoreService.get_checks_for_agent(db, agent)
    ]
    held = b if runner is a else a
    if own:
        script.assignment_mode, script.agent_selector = "manual", None
        script.agent_id = held.id
        await db.flush()
    # The script comes to the agents after the check: a secret kept from scripts is not
    # given to an agent that runs one already.
    placed = script.assignment_mode, script.agent_selector, script.agent_id
    script.assignment_mode, script.agent_selector = "manual", None
    script.agent_id = c.id
    await db.flush()
    assert (await make_secret(admin, a, b)).status_code == 201
    assert (await make_login(admin, held)).status_code == 201
    script.assignment_mode, script.agent_selector, script.agent_id = placed
    await db.flush()

    async def secret() -> dict[str, Any]:
        listed = await CheckApiCoreService.check_list_for_agent(
            db, held.id, verified_key_hash=held.api_key_hash, features=AGENT_FEATURES
        )
        checks = listed.model_dump(mode="json")["checks"]
        (one,) = [s for check in checks for s in check["secrets"]]
        return one

    assert "synthetic" in (await secret())["refused"]
    before = await AgentAssignmentCoreService.config_version(db, held)

    gone = await admin.delete(f"{CHECKS}/{script.id}")

    assert gone.is_success, gone.text
    await db.refresh(held)
    assert (await secret())["value"] == VALUE
    assert await AgentAssignmentCoreService.config_version(db, held) != before
