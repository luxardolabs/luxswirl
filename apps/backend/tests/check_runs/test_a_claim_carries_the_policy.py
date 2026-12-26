"""An empty claim must not tell the agent that private networks are open."""

from __future__ import annotations

import pytest
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.check_runs import CHECKS, add_agent, api, claim, http_body, token_of
from fixtures.envelope import api_body
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("a_run_waits", [True, False], ids=["control", "empty"])
async def test_a_claim_carries_the_policy(db: AsyncSession, a_run_waits: bool) -> None:
    agent = await add_agent(db)
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, "security.block_private_networks", True)
    async with api() as client:
        if a_run_waits:
            asked = await client.post(
                f"{CHECKS}/test",
                json=http_body(agent.id, target="https://93.184.216.34/"),
                headers=await token_of(db, "editor"),
            )
            assert asked.status_code == 202, asked.text
        got = api_body(await claim(client, agent.id))
    assert len(got["runs"]) == int(a_run_waits)
    # None says nothing: the agent keeps the policy it has.
    assert got["block_private_networks"] is (True if a_run_waits else None)
