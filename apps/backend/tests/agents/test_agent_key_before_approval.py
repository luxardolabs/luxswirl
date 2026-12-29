"""An agent awaiting approval gets no key, and one whose recovery secret a
revoke voided is not approved: neither could ever connect."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import ValidationException
from app.crud.agent_crud import AgentCRUD
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from fixtures.factories import make_agent
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _registered(db: AsyncSession, status: str) -> UUID:
    option, _ = await AgentCoreService.register_agent(db, hostname="k.test")
    if status == "rejected":
        await AgentCoreService.reject_agent(db, option.id)
    return option.id


@pytest.mark.parametrize("status", ["pending", "rejected"])
@pytest.mark.parametrize(
    "make",
    [AgentKeyCoreService.generate_agent_key, AgentKeyCoreService.regenerate_agent_key],
    ids=["generate", "regenerate"],
)
async def test_no_key_is_made_for_an_agent_awaiting_approval(
    db: AsyncSession, make, status: str
) -> None:
    agent_id = await _registered(db, status)

    with pytest.raises(ValidationException, match="approve it"):
        await make(db, agent_id)

    agent = await AgentCoreService.get_agent_by_id(db, agent_id)
    assert agent.api_key_hash is None


@pytest.mark.parametrize("status", ["pending", "rejected"])
async def test_the_claim_itself_takes_no_agent_awaiting_approval(
    db: AsyncSession, status: str
) -> None:
    agent_id = await _registered(db, status)
    assert await AgentCRUD.claim_initial_api_key(db, agent_id, "h", utc_now()) is None


@pytest.mark.parametrize("status", ["pending", "rejected"])
async def test_an_agent_whose_secret_was_voided_is_not_approved(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    agent_id = await _registered(db, status)
    await AgentKeyCoreService.revoke_agent_key(db, agent_id)

    with pytest.raises(ValidationException, match="recovery secret was voided"):
        await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)

    agent = await AgentCoreService.get_agent_by_id(db, agent_id)
    assert agent.approval_status == status


async def test_with_authentication_off_a_voided_secret_stops_no_approval(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", False)
    agent_id = await _registered(db, "pending")
    await AgentKeyCoreService.revoke_agent_key(db, agent_id)
    agent, _ = await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)
    assert agent.approval_status == "active"


async def test_an_agent_from_before_recovery_secrets_is_approved(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    legacy = make_agent(
        approval_status="pending", first_seen=utc_now() - timedelta(days=400)
    )
    db.add(legacy)
    await db.flush()
    agent, _ = await AgentCoreService.approve_agent(db, legacy.id, actor_is_admin=True)
    assert agent.approval_status == "active"


async def test_regenerate_promises_recovery_only_to_an_agent_that_can(
    db: AsyncSession,
) -> None:
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        said = (await mcp.tools())["regenerate_agent_key"]["description"]
    assert "active" in said
    assert "revoke" in said
