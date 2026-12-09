"""Where an editor's agent change would put a synthetic check placed by
selector: an approval of an agent a replicate check selects, a swap between
distribute pools, a retag into a disabled any-mode selector, and a rename into
an agent_ids selector no agent matches yet are each refused.
"""

from __future__ import annotations

import pytest
from app.core.exceptions import AuthorizationException
from app.models.agent_model import Agent
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _synthetic(owner: Agent, mode: str, selector: dict, *, enabled: bool = True):
    return make_check(
        agent_id=owner.id,
        check_type="synthetic",
        target="https://a.example",
        script_code="await page.goto(target)",
        assignment_mode=mode,
        agent_selector=selector,
        enabled=enabled,
    )


async def test_an_editor_cannot_approve_an_agent_a_synthetic_selects(
    db: AsyncSession,
) -> None:
    owner = make_agent(tags=["role:other"])
    pending = make_agent(approval_status="pending", tags=["role:browser"])
    db.add_all([owner, pending])
    await db.flush()
    db.add(_synthetic(owner, "replicate", {"tags": ["role:browser"]}))
    await db.flush()
    with pytest.raises(AuthorizationException):
        await AgentCoreService.approve_agent(db, pending.id, actor_is_admin=False)


async def test_an_editors_swap_of_distribute_pools_is_refused(
    db: AsyncSession,
) -> None:
    owner = make_agent(tags=["role:other"])
    agent = make_agent(tags=["pool:a"])
    db.add_all([owner, agent])
    await db.flush()
    db.add_all(
        [
            _synthetic(owner, "distribute", {"tags": ["pool:a"]}),
            _synthetic(owner, "distribute", {"tags": ["pool:b"]}),
        ]
    )
    await db.flush()
    with pytest.raises(AuthorizationException):
        await AgentCoreService.update_agent(
            db, agent.id, AgentUpdate(tags=["pool:b"]), actor_is_admin=False
        )


async def test_an_editors_retag_into_a_disabled_any_mode_selector_is_refused(
    db: AsyncSession,
) -> None:
    owner = make_agent(tags=["role:other"])
    agent = make_agent(tags=["zone:a"])
    db.add_all([owner, agent])
    await db.flush()
    db.add(
        _synthetic(
            owner,
            "replicate",
            {"tags": ["nobody-yet", "x"], "match_mode": "any"},
            enabled=False,
        )
    )
    await db.flush()
    with pytest.raises(AuthorizationException):
        await AgentCoreService.update_agent(
            db,
            agent.id,
            AgentUpdate(tags=["zone:a", "nobody-yet"]),
            actor_is_admin=False,
        )


async def test_an_editors_rename_into_an_unmatched_agent_ids_selector_is_refused(
    db: AsyncSession,
) -> None:
    owner = make_agent(tags=["role:other"])
    agent = make_agent(agent_name="plain")
    db.add_all([owner, agent])
    await db.flush()
    db.add(_synthetic(owner, "distribute", {"agent_ids": ["future-browser"]}))
    await db.flush()
    with pytest.raises(AuthorizationException):
        await AgentCoreService.update_agent(
            db,
            agent.id,
            AgentUpdate(agent_name="future-browser"),
            actor_is_admin=False,
        )
