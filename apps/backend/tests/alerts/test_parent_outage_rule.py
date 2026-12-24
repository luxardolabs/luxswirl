"""A parent mutes its dependents only while it is down: enabled, and with a
failing latest result, recent enough, on an agent that runs it now."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import make_check, make_check_result
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _parent(scene: Scene, **over: Any) -> Check:
    """A parent of the scene's check, run as the check is unless told."""
    parent = make_check(
        **{
            "agent_id": scene.agents[0].id,
            "assignment_mode": scene.check.assignment_mode,
            "agent_selector": scene.check.agent_selector,
            "display_name": "gateway",
            **over,
        }
    )
    scene.db.add(parent)
    await scene.db.flush()
    scene.check.depends_on_check_id = parent.id
    await scene.db.flush()
    return parent


async def _ran(scene: Scene, parent: Check, who: Agent, ok: bool, ago: int) -> None:
    scene.db.add(
        make_check_result(
            check_id=parent.id,
            agent_id=who.id,
            success=ok,
            timestamp=utc_now() - timedelta(seconds=ago),
        )
    )
    await scene.db.flush()


async def _dot(scene: Scene) -> bool | None:
    """The parent's dot on the child's panel: up, down, or neither."""
    info = await CheckDependencyCoreService.get_dependency_info(
        scene.db, scene.check.id
    )
    latest = info["parent_latest_result"]
    return None if latest is None else latest.success


@pytest.mark.parametrize(
    ("parent_is", "failed_ago", "told", "dot"),
    [
        ("down", 20, [], False),
        ("disabled", 20, ["down"], None),
        ("silent", 86_400, ["down"], None),
    ],
)
async def test_only_a_parent_that_is_down_mutes(
    db: AsyncSession,
    wire: Wire,
    parent_is: str,
    failed_ago: int,
    told: list[str],
    dot: bool | None,
) -> None:
    scene = await make_scene(db)
    (agent,) = scene.agents
    parent = await _parent(scene, enabled=parent_is != "disabled")
    await _ran(scene, parent, agent, False, failed_ago)
    for n in range(3):
        await scene.report(agent, utc_now() - timedelta(seconds=30 - n), False)

    assert wire.told() == told
    assert await _dot(scene) is dot


async def test_a_buffered_child_result_is_judged_at_its_own_time(
    db: AsyncSession, wire: Wire
) -> None:
    """Child and parent both failed an hour ago, their agent cut off since:
    the parent's failure is recent to the child's."""
    scene = await make_scene(db)
    (agent,) = scene.agents
    parent = await _parent(scene)
    await _ran(scene, parent, agent, False, 3610)
    await scene.report(agent, utc_now() - timedelta(seconds=3600), False)

    assert wire.told() == []


@pytest.mark.parametrize("last", ["failing", "healthy"])
async def test_a_parent_two_agents_run_is_down_while_either_fails(
    db: AsyncSession, wire: Wire, last: str
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    parent = await _parent(scene)
    await _ran(scene, parent, a, False, 40 if last == "healthy" else 20)
    await _ran(scene, parent, b, True, 30)
    await scene.report(a, utc_now() - timedelta(seconds=10), False)

    assert wire.told() == []
    assert await _dot(scene) is False


async def test_an_agent_that_no_longer_runs_the_parent_does_not_decide_it(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    parent = await _parent(scene, agent_selector={"agent_ids": [b.agent_name]})
    await _ran(scene, parent, b, True, 30)
    await _ran(scene, parent, a, False, 20)
    await scene.report(b, utc_now() - timedelta(seconds=10), False)

    assert wire.told() == ["down"]
    assert await _dot(scene) is True


@pytest.mark.parametrize("moved", [False, True], ids=["control", "moved"])
async def test_a_down_parent_mutes_through_its_move_to_another_agent(
    db: AsyncSession, wire: Wire, moved: bool
) -> None:
    scene = await make_scene(db, agents=3)
    child, *pool = scene.agents
    parent = await _parent(
        scene,
        agent_id=pool[0].id,
        assignment_mode="distribute",
        agent_selector={"agent_ids": [agent.agent_name for agent in pool]},
    )
    [owner_id] = await AgentAssignmentCoreService.agents_running(db, parent)
    (owner,) = (agent for agent in pool if agent.id == owner_id)
    await _ran(scene, parent, owner, False, 20)
    if moved:
        owner.status = "offline"
        await db.flush()
    await scene.report(child, utc_now(), False)
    assert (wire.told(), await _dot(scene)) == ([], False)

    # The agent it moved to finds it up.
    (other,) = (agent for agent in pool if agent is not owner)
    await _ran(scene, parent, other, True, 1)
    await scene.report(child, utc_now(), False)
    assert (wire.told(), await _dot(scene)) == (
        (["down"], True) if moved else ([], False)
    )


@pytest.mark.parametrize("fast_by", [0, 120, 200, 290])
async def test_a_parent_mutes_the_child_of_a_fast_clocked_agent(
    db: AsyncSession, wire: Wire, fast_by: int
) -> None:
    scene = await make_scene(db, agents=2)
    child, other = scene.agents
    parent = await _parent(scene, agent_id=other.id)
    await _ran(scene, parent, other, False, 45)
    clock = utc_now() + timedelta(seconds=fast_by)
    await scene.report(child, clock, False, sent_at=clock)

    assert wire.told() == []
