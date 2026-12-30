"""A check stays quiet about failures its parent failed with, up to the parent's return.

A run is stamped with its start and reports its last attempt: a parent that passes on a
retry reads as up from a moment at which it still failed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

import pytest
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.enum_model import UserRole
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.insight_core_service import InsightCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import make_alert_check_mapping, make_check
from fixtures.outbox import deliver_in
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


class Run(NamedTuple):
    """One run of a check: when it began, and how it ended."""

    check: Check
    at: datetime
    ok: bool
    attempts: int = 1


async def send(
    scene: Scene,
    who: Agent,
    runs: Sequence[Run],
    *,
    stored: bool = False,
    stored_left: bool = False,
    late_through: datetime | None = None,
    decide: bool = True,
) -> None:
    """One report of an agent, as this release's send it."""
    answer = await CheckResultCoreService.process_agent_submission(
        scene.db,
        AgentReportSubmission.model_validate(
            {
                "agent_id": str(who.id),
                "timestamp": utc_now().isoformat(),
                "stored": stored,
                "stored_left": stored_left,
                "late_through": late_through.isoformat() if late_through else None,
                "checks": [
                    {
                        "timestamp": run.at.isoformat(),
                        "success": run.ok,
                        "latency_ms": 5.0 if run.ok else None,
                        "error": None if run.ok else "timeout",
                        "metrics": json.loads(json.dumps({"attempts": run.attempts})),
                        "check_id": str(run.check.id),
                        "display_name": run.check.display_name,
                        "check_type": "ping",
                        "target": "192.0.2.10",
                    }
                    for run in runs
                ],
            }
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    if decide:
        await deliver_in(scene.db)


async def family(
    db: AsyncSession, *children: str, failures: int = 3, agents: int = 1, **over: object
) -> tuple[Scene, dict[str, Check]]:
    """A parent (5 s timeout, two retries 30 s apart) and the checks that depend on it,
    an alert after `failures` failures in a row on every one."""
    scene = await make_scene(
        db,
        agents=agents,
        display_name="parent",
        retry_attempts=2,
        alert={
            "trigger_config": {
                "on_status": ["error"],
                "consecutive_failures": failures,
            }
        },
        **over,
    )
    checks = {"parent": scene.check}
    for name in children:
        child = make_check(
            agent_id=scene.agents[-1].id,
            display_name=name,
            timeout_seconds=15,
            depends_on_check_id=scene.check.id,
        )
        db.add(child)
        await db.flush()
        db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=child.id))
        checks[name] = child
    await db.flush()
    return scene, checks


def told(wire: Wire) -> list[str]:
    return [
        f"{context.check_name} {'up' if context.is_recovery else 'down'}"
        for _, context in wire.got
    ]


@pytest.mark.parametrize("order", ["live-first", "stored-first", "in-time"])
async def test_a_three_minute_outage_whose_parent_came_back_on_a_retry(
    db: AsyncSession, wire: Wire, order: str
) -> None:
    """The internet of a site was gone for three minutes, its agent cut off with it.
    The parent failed twice and passed on its second attempt; `before` failed for the
    third time just before that run of the parent's began, `after` just after."""
    scene, checks = await family(db, "before", "after")
    (agent,) = scene.agents
    parent, before, after = checks.values()
    # 15:05:54, as the first notice went out.
    start = utc_now() - timedelta(seconds=234)

    def minute(n: int, *, ok: bool, retried: bool = False) -> list[Run]:
        at = start + timedelta(minutes=n)
        return [
            Run(before, at + timedelta(seconds=14.232), ok),
            Run(
                parent,
                at + timedelta(seconds=14.648),
                ok or retried,
                1 if ok else 2,
            ),
            Run(after, at + timedelta(seconds=14.8), ok),
        ]

    await send(scene, agent, minute(0, ok=True))
    cut_off = [*minute(1, ok=False), *minute(2, ok=False)]
    back = minute(3, ok=False, retried=True)
    if order == "in-time":
        for n in (1, 2):
            await send(scene, agent, minute(n, ok=False))
        await send(scene, agent, back)
    elif order == "live-first":
        await send(scene, agent, back, stored_left=True, late_through=start)
        await send(scene, agent, cut_off, stored=True)
    else:
        await send(scene, agent, cut_off, stored=True)
        await send(scene, agent, back)
    assert told(wire) == []

    await send(
        scene,
        agent,
        [run._replace(at=min(run.at, utc_now())) for run in minute(4, ok=True)],
    )
    assert told(wire) == []


class Played:
    """A parent and a check that depends on it, run after run, each run sent as it ends."""

    def __init__(self, scene: Scene, checks: dict[str, Check], wire: Wire) -> None:
        self.scene, self.checks, self.wire = scene, checks, wire
        self.start = utc_now() - timedelta(hours=2)

    async def run(
        self, name: str, minute: float, ok: bool, attempts: int = 1
    ) -> list[str]:
        """What is told by one run; `minute` is when it began."""
        before = len(self.wire.got)
        at = self.start + timedelta(minutes=minute)
        await send(
            self.scene, self.scene.agents[0], [Run(self.checks[name], at, ok, attempts)]
        )
        return told(self.wire)[before:]


async def _played(db: AsyncSession, wire: Wire, failures: int = 1) -> Played:
    scene, checks = await family(db, "child", failures=failures)
    # The parent's own outages are told by nobody here.
    await db.execute(
        delete(AlertCheckMapping).where(
            AlertCheckMapping.check_id == checks["parent"].id
        )
    )
    return Played(scene, checks, wire)


async def test_told_at_the_next_failure_after_the_parent_is_back(
    db: AsyncSession, wire: Wire
) -> None:
    """The parent passed on its retry, 35 seconds into its run. A failure begun before
    then is held, the next is told, once, and its end too."""
    played = await _played(db, wire, failures=2)
    await played.run("child", 0, True)
    await played.run("parent", 0.1, True)
    assert await played.run("child", 1, False) == []
    assert await played.run("parent", 1.1, False, 2) == []
    assert await played.run("child", 2, False) == []
    # Its first attempt failed; the child's own run began during the wait.
    assert await played.run("parent", 2.1, True, 2) == []
    assert await played.run("child", 2.5, False) == []

    assert await played.run("child", 3, False) == ["child down"]
    assert await played.run("child", 4, False) == []
    assert await played.run("child", 5, True) == ["child up"]


async def test_a_parent_down_early_in_the_failures_and_back_since_holds_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire, failures=3)
    await played.run("parent", 0, False)
    assert await played.run("child", 0.1, False) == []
    await played.run("parent", 1, True)
    assert await played.run("child", 1.1, False) == []
    assert await played.run("child", 2.1, False) == ["child down"]


async def test_a_parent_that_always_needs_its_retry_does_not_mute_for_ever(
    db: AsyncSession, wire: Wire
) -> None:
    """Each run of the child begins while the parent waits for its second attempt."""
    played = await _played(db, wire)
    said = []
    for minute in range(6):
        await played.run("parent", minute, True, 2)
        said.append(await played.run("child", minute + 0.2, False))
    assert said == [[], [], [], ["child down"], [], []]


async def test_a_parent_down_whenever_the_child_looks_does_not_mute_for_ever(
    db: AsyncSession, wire: Wire
) -> None:
    """The parent is down every other minute, and the child runs every other minute."""
    played = await _played(db, wire, failures=1)
    said = []
    for minute in range(0, 12, 2):
        await played.run("parent", minute, False)
        said.append(await played.run("child", minute + 0.2, False))
        await played.run("parent", minute + 1, True)
    assert said == [[], [], [], ["child down"], [], []]


async def test_what_came_back_before_the_failures_is_not_counted(
    db: AsyncSession, wire: Wire
) -> None:
    """The parent flapped all morning while the child was well."""
    played = await _played(db, wire, failures=9)
    for minute in range(0, 20, 2):
        await played.run("parent", minute, False)
        await played.run("parent", minute + 1, True)
        await played.run("child", minute + 1.5, True)
    played.scene.alert.trigger_config = {
        "on_status": ["error"],
        "consecutive_failures": 1,
    }
    await db.flush()
    await played.run("parent", 20, True, 2)
    assert await played.run("child", 20.2, False) == []
    rows = await db.scalars(
        select(NotificationLog.error_message).where(
            NotificationLog.check_id == played.checks["child"].id
        )
    )
    assert set(rows) == {"Suppressed: parent check 'parent' has only just come back"}


async def test_a_slow_check_is_held_by_the_same_rule(
    db: AsyncSession, wire: Wire
) -> None:
    """A latency alert: the child answers too slowly while its parent is down, and is
    told of once the parent is back."""
    played = await _played(db, wire)
    scene = played.scene
    scene.alert.trigger_type = "threshold"
    scene.alert.trigger_config = {"metric": "latency_ms", "operator": ">", "value": 1}
    await db.flush()
    await played.run("parent", 0, False)
    assert await played.run("child", 0.2, True) == []
    await played.run("parent", 1, True, 2)
    assert await played.run("child", 1.2, True) == []
    assert await played.run("child", 2.2, True) == ["child down"]


async def test_the_explanation_says_what_holds_the_last_failure(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    played.start = utc_now() - timedelta(minutes=3)

    async def held() -> str:
        told_of = await InsightCoreService.explain_alerts(
            db, UserRole.ADMIN, played.checks["child"].id
        )
        assert told_of.would_tell == (not told_of.alerts[0].held_by)
        return "; ".join(told_of.alerts[0].held_by)

    await played.run("parent", 0, False)
    await played.run("child", 0.2, False)
    assert await held() == "The check it depends on, parent, is down"
    await played.run("parent", 1, True, 2)
    await played.run("child", 1.2, False)
    assert "parent, has only just come back" in await held()
    assert await played.run("child", 2.2, False) == ["child down"]
    assert await held() == ""


async def test_an_outage_says_what_held_its_notice_and_that_it_was_told_in_the_end(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _played(db, wire)
    played.start = utc_now() - timedelta(minutes=4)

    async def outage() -> tuple[bool, list[str | None]]:
        happened = await InsightCoreService.what_happened(
            db, UserRole.VIEWER, 1, limit=10
        )
        (of_child,) = [each for each in happened.outages if each.check_name == "child"]
        return of_child.told, [notice.why_not_sent for notice in of_child.notices]

    held = "Suppressed: parent check 'parent' is down"
    await played.run("parent", 0, False)
    await played.run("child", 0.2, False)
    assert await outage() == (False, [held])
    await played.run("parent", 1, True)
    assert await played.run("child", 1.2, False) == ["child down"]
    is_told, why = await outage()
    assert is_told
    assert sorted(why, key=str) == [None, held]
    assert await played.run("child", 2.2, True) == ["child up"]
