"""The stale-agent cleanup deletes no check another agent still runs: an agent that
owns a replicate or distribute check a live agent's tags or name reach is kept, and
the run says so."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.cleanup_core_service import cleanup_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def _seed(
    maker,
    *,
    mode: str = "replicate",
    enabled: bool = True,
    other_seen: datetime | None = None,
    other_status: str = "active",
    reaches: str = "other",
) -> None:
    old = utc_now() - timedelta(days=40)
    async with maker() as s:
        owner = make_agent(agent_name="owner", last_seen=old)
        plain = make_agent(agent_name="plain", last_seen=old)
        other = make_agent(
            agent_name="other",
            last_seen=other_seen or utc_now(),
            approval_status=other_status,
        )
        s.add_all([owner, plain, other])
        await s.flush()
        selector: dict[str, Any] = {"agent_ids": ["owner", reaches]}
        s.add_all(
            [
                make_check(
                    agent_id=owner.id,
                    display_name="shared",
                    assignment_mode=mode,
                    agent_selector=None if mode == "manual" else selector,
                    enabled=enabled,
                ),
                make_check(agent_id=plain.id, display_name="alone"),
            ]
        )
        await s.commit()


async def _left(maker) -> tuple[set[str | None], set[str]]:
    async with maker() as s:
        return (
            set(await s.scalars(select(Agent.agent_name))),
            set(await s.scalars(select(Check.display_name))),
        )


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_an_agent_whose_check_a_live_agent_runs_is_kept(
    worker_db, mode: str, enabled: bool
) -> None:
    await _seed(worker_db, mode=mode, enabled=enabled)
    outcome = await cleanup_stale_agents(inactive_days=30)
    assert await _left(worker_db) == ({"owner", "other"}, {"shared"})
    assert (outcome["deleted"], outcome["agents"]) == (1, ["plain"])
    assert outcome["kept"] == ["owner"]
    assert "errors" not in outcome


@pytest.mark.parametrize(
    "seed",
    [
        {"mode": "manual"},
        {"reaches": "nobody"},
        {"other_status": "disabled"},
        {"other_seen": utc_now() - timedelta(days=50)},
    ],
    ids=["manual", "reaches-no-one", "other-disabled", "other-stale-too"],
)
async def test_one_whose_checks_no_live_agent_runs_is_deleted(
    worker_db, seed: dict[str, Any]
) -> None:
    await _seed(worker_db, **seed)
    outcome = await cleanup_stale_agents(inactive_days=30)
    assert {"owner", "plain"} <= set(outcome["agents"])
    assert outcome["kept"] == []
    names, checks = await _left(worker_db)
    assert not {"owner", "plain"} & names and not checks
