"""An agent may depend on a check another agent runs: its silence is told only once that
check, and what it depends on, is up and the agent has had time for a heartbeat since."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from alerts.test_silence_alerts import _agent, _alert, _check, _evaluate, _rows
from app.core.alert_state import AGENT_OFFLINE, AGENT_ONLINE, PARENT_DOWN
from app.core.datetime_utils import utc_now
from app.core.exceptions import ValidationException
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import UserRole
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.insight_core_service import InsightCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_check, make_check_result
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# A run: seconds ago, whether it passed, and in how many attempts (one by default).
Ran = tuple[int, bool] | tuple[int, bool, int]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _runs(db: AsyncSession, check: Check, runs: list[Ran]) -> None:
    """The runs of a check there are from now on."""
    await db.execute(delete(CheckResult).where(CheckResult.check_id == check.id))
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=check.agent_id,
            timestamp=utc_now() - timedelta(seconds=run[0]),
            success=run[1],
            metrics=json.dumps({"attempts": run[2] if len(run) == 3 else 1}),
        )
        for run in runs
    )
    await db.flush()


async def _site(
    db: AsyncSession, silent_for: int = 300, **parent: Any
) -> tuple[Agent, Check, Alert]:
    """An agent that heartbeats each minute, last heard `silent_for` seconds ago, the
    check of another agent it depends on, and the alert of its silence."""
    now = utc_now()
    home = await _agent(db, last_seen=now)
    site = await _agent(
        db, last_seen=now - timedelta(seconds=silent_for), heartbeat_interval=60
    )
    link = await _check(
        db, home, last_result_ago=None, display_name="link", retry_attempts=2, **parent
    )
    own = await _check(db, site, last_result_ago=None)
    site.depends_on_check_id = link.id
    alert = await _alert(db, "agent_offline", [own], resend_interval_minutes=None)
    return site, link, alert


@pytest.mark.parametrize(
    ("silent_for", "runs", "told"),
    [
        pytest.param(300, [(200, False), (20, False)], [], id="down"),
        pytest.param(300, [(200, False), (30, True)], [], id="back-just-now"),
        pytest.param(300, [(200, False), (140, True)], ["down"], id="back-since"),
        pytest.param(300, [(140, True, 2)], [], id="back-on-a-retry"),
        pytest.param(300, [(200, True), (20, True)], ["down"], id="up"),
        pytest.param(300, [(900, False)], ["down"], id="says-nothing"),
        pytest.param(280, [(330, False), (290, True)], ["down"], id="back-before"),
        pytest.param(
            900,
            [(second, second % 120 != 0) for second in range(60, 900, 60)],
            ["down"],
            id="flaps",
        ),
    ],
)
async def test_what_the_check_says_of_the_silence(
    db: AsyncSession, wire: Wire, silent_for: int, runs: list[Ran], told: list[str]
) -> None:
    _, link, _ = await _site(db, silent_for)
    await _runs(db, link, runs)

    await _evaluate(db)

    assert wire.told() == told


async def test_a_disabled_check_holds_nothing(db: AsyncSession, wire: Wire) -> None:
    _, link, _ = await _site(db, enabled=False)
    await _runs(db, link, [(20, False)])
    await _evaluate(db)
    assert wire.told() == ["down"]


async def test_held_once_then_told_and_its_end(db: AsyncSession, wire: Wire) -> None:
    site, link, alert = await _site(db)
    await _runs(db, link, [(20, False)])
    await _evaluate(db)
    await _evaluate(db)
    (row,) = await _rows(db, alert)
    assert (row.notification_hash, row.error_message, row.agent_id) == (
        PARENT_DOWN,
        "Suppressed: parent check 'link' is down",
        site.id,
    )
    shown = await InsightCoreService._notices(db, UserRole.ADMIN, [row.id])
    assert shown[row.id].headline.endswith(" is OFFLINE")

    await _runs(db, link, [(400, False), (200, True), (20, True)])
    await _evaluate(db)
    await _evaluate(db)
    assert wire.told() == ["down"]

    # It goes down again: no news of an outage already told of.
    await _runs(db, link, [(20, False)])
    await _evaluate(db)
    site.last_seen = utc_now()
    await db.flush()
    await _evaluate(db)
    await _evaluate(db)
    assert wire.told() == ["down", "up"]
    assert [row.notification_hash for row in await _rows(db, alert)] == [
        PARENT_DOWN,
        AGENT_OFFLINE,
        AGENT_ONLINE,
    ]


async def test_a_silence_over_while_it_was_held_is_told_by_nobody(
    db: AsyncSession, wire: Wire
) -> None:
    site, link, alert = await _site(db)
    await _runs(db, link, [(20, False)])
    await _evaluate(db)
    assert await AlertEvaluationCoreService.start_afresh(db, alert) == 0
    site.last_seen = utc_now()
    await db.flush()
    await _evaluate(db)
    assert wire.told() == []


async def test_a_check_above_the_parent_holds_it_too(
    db: AsyncSession, wire: Wire
) -> None:
    site, link, alert = await _site(db)
    router = await _check(
        db, await _agent(db), last_result_ago=None, display_name="router"
    )
    link.depends_on_check_id = router.id
    await _runs(db, router, [(20, False)])
    await _evaluate(db)
    assert wire.told() == []
    assert [row.error_message for row in await _rows(db, alert)] == [
        "Suppressed: 'router', which it depends on through 'link', is down"
    ]


async def test_what_the_silent_agent_said_of_the_check_is_not_asked(
    db: AsyncSession, wire: Wire
) -> None:
    """Both agents run it: the silent one's last word was a failure."""
    site, link, _ = await _site(db)
    link.assignment_mode = "replicate"
    link.agent_selector = {"tags": ["x"], "match_mode": "any"}
    home = await db.get_one(Agent, link.agent_id)
    home.tags = site.tags = ["x"]
    await _runs(db, link, [(200, True), (20, True)])
    db.add(
        make_check_result(
            check_id=link.id,
            agent_id=site.id,
            success=False,
            timestamp=utc_now() - timedelta(seconds=100),
        )
    )
    await db.flush()
    await _evaluate(db)
    assert wire.told() == ["down"]


# ── setting it, and deletes of the check ─────────────────────────────────────


async def _depend(db: AsyncSession, agent: Agent, on: object) -> Agent:
    return await AgentCoreService.update_agent(
        db,
        agent.id,
        AgentUpdate.model_validate({"depends_on_check_id": on}),
        actor_is_admin=False,
    )


async def test_the_parent_is_a_check_another_agent_runs(db: AsyncSession) -> None:
    site, link, _ = await _site(db)
    own = await _check(db, site, last_result_ago=None, display_name="own")
    beat = make_check(agent_id=link.agent_id, check_type="heartbeat")
    db.add(beat)
    await db.flush()

    for refused, why in (
        (own.id, "runs on this agent alone"),
        (beat.id, "heartbeat"),
        ("00000000-0000-0000-0000-00000000abcd", "not found"),
    ):
        with pytest.raises(ValidationException, match=why):
            await _depend(db, site, refused)
    assert (await _depend(db, site, None)).depends_on_check_id is None
    assert (await _depend(db, site, link.id)).depends_on_check_id == link.id


@pytest.mark.parametrize("path", ["single", "bulk"])
async def test_a_delete_of_the_check_moves_the_agent_up(
    db: AsyncSession, path: str
) -> None:
    """To the nearest check above that stays; to none when there is none."""
    site, link, _ = await _site(db)
    router = await _check(
        db, await _agent(db), last_result_ago=None, display_name="router"
    )
    link.depends_on_check_id = router.id
    await db.flush()

    async def remove(check: Check) -> None:
        if path == "single":
            await CheckCoreService.delete_check(db, check.id)
        else:
            done = await CheckCoreService.bulk_delete(
                db, [check.id], actor_is_admin=False
            )
            assert done["success_count"] == 1, done
        await db.flush()
        db.expire(site)
        await db.refresh(site)

    said = await CheckDependencyCoreService.told_delete(
        db, check_ids=[link.id], actor_is_admin=False
    )
    assert said == "Agents that move up: 1 to 'router'."
    await remove(link)
    assert site.depends_on_check_id == router.id

    said = await CheckDependencyCoreService.told_delete(
        db, check_ids=[router.id], actor_is_admin=False
    )
    assert said == "Agents left with no parent: 1."
    await remove(router)
    assert site.depends_on_check_id is None


async def test_a_delete_of_the_checks_agent_moves_the_agent_up(
    db: AsyncSession,
) -> None:
    site, link, _ = await _site(db)
    router = await _check(
        db, await _agent(db), last_result_ago=None, display_name="router"
    )
    link.depends_on_check_id = router.id
    await db.flush()
    await AgentCoreService.delete_agent(db, link.agent_id, actor_is_admin=True)
    await db.refresh(site)
    assert site.depends_on_check_id == router.id
