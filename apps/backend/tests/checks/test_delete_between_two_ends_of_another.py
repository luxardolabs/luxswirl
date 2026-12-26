"""A single delete beside one that removes what is above and below its check, and
deletes that move thousands of dependents."""

from __future__ import annotations

import asyncio
import random
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.dependency_chain import DependencyLinks
from app.core.exceptions import CheckBusyException, NotFoundException
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.cleanup_core_service import delete_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text

pytestmark = pytest.mark.integration


async def _attempt(worker_db: Any, write: Any, *, job: bool) -> str:
    async with worker_db() as s:
        await s.execute(text(f"SET LOCAL statement_timeout = {0 if job else 5000}"))
        try:
            result = await write(s)
            await s.commit()
            errors = result["errors"] if isinstance(result, dict) else []
            # A check another delete removed first is that bulk delete's to report.
            unexpected = [error for error in errors if "not found" not in error]
            return f"failed: {unexpected[0]}" if unexpected else "committed"
        except CheckBusyException:
            await s.rollback()
            return "busy"
        except NotFoundException:
            await s.rollback()
            return "gone"
        except Exception as exc:
            await s.rollback()
            return f"{type(exc).__name__}: {str(exc)[:160]}"


async def _site(worker_db: Any, *, low_first: bool) -> tuple[UUID, UUID, UUID, UUID]:
    """top (agent two) <- mid (agent one) <- low (agent two); `low_first`: low's id
    sorts before top's. Returns top, mid, low, agent two."""
    async with worker_db() as s:
        one, two = make_agent(), make_agent()
        two.last_seen = utc_now() - timedelta(days=90)
        two.approval_status = "active"
        one.last_seen = utc_now()
        s.add_all([one, two])
        await s.flush()
        ends = [make_check(agent_id=two.id, display_name=n) for n in ("a", "b")]
        mid = make_check(agent_id=one.id, display_name="mid")
        s.add_all([*ends, mid])
        await s.flush()
        ends.sort(key=lambda c: c.id)
        low, top = ends if low_first else reversed(ends)
        mid.depends_on_check_id = top.id
        await s.flush()
        low.depends_on_check_id = mid.id
        await s.flush()
        found = (top.id, mid.id, low.id, two.id)
        await s.commit()
        return found


async def _stale(s: Any, agent: UUID) -> None:
    row = await s.get_one(Agent, agent)
    assert row.last_seen < utc_now() - timedelta(days=60)
    assert await delete_stale_agents(s, utc_now() - timedelta(days=60)) == 1


def _wide(kind: str, top: UUID, low: UUID, agent: UUID) -> Any:
    if kind == "stale":
        return lambda s: _stale(s, agent)
    if kind == "agent":
        return lambda s: AgentCoreService.delete_agent(s, agent, actor_is_admin=True)
    return lambda s: CheckCoreService.bulk_delete(s, [top, low], actor_is_admin=True)


@pytest.mark.parametrize("low_first", [False, True], ids=["control", "low-id-first"])
@pytest.mark.parametrize("kind", ["agent", "bulk", "stale"])
async def test_a_single_delete_between_the_two_ends_another_delete_removes(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, kind: str, low_first: bool
) -> None:
    top, mid, low, agent = await _site(worker_db, low_first=low_first)
    real = CheckCRUD.hold_dependents_of
    reached = asyncio.Event()

    async def paused(db: Any, check_ids: Any) -> Any:
        if list(check_ids) == [mid]:
            reached.set()
            await asyncio.sleep(0.7)
        return await real(db, check_ids)

    monkeypatch.setattr(CheckCRUD, "hold_dependents_of", staticmethod(paused))
    single = asyncio.create_task(
        _attempt(worker_db, lambda s: CheckCoreService.delete_check(s, mid), job=False)
    )
    await reached.wait()
    wide = asyncio.create_task(
        _attempt(worker_db, _wide(kind, top, low, agent), job=True)
    )
    outcomes = await asyncio.wait_for(asyncio.gather(single, wide), 60)
    assert set(outcomes) <= {"committed", "busy", "gone"}, outcomes


@pytest.mark.parametrize("count", [200, 5000])
async def test_a_request_deletes_a_check_with_many_dependents(
    worker_db: Any, count: int
) -> None:
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        top = make_check(agent_id=agent.id, display_name="top")
        s.add(top)
        await s.flush()
        mid = make_check(
            agent_id=agent.id, display_name="mid", depends_on_check_id=top.id
        )
        s.add(mid)
        await s.flush()
        s.add_all(
            make_check(
                agent_id=agent.id, display_name=f"d{n}", depends_on_check_id=mid.id
            )
            for n in range(count)
        )
        ids = (top.id, mid.id)
        await s.commit()
    outcome = await _attempt(
        worker_db, lambda s: CheckCoreService.delete_check(s, ids[1]), job=False
    )
    assert outcome == "committed"
    async with worker_db() as s:
        parents = set(
            await s.scalars(select(Check.depends_on_check_id).where(Check.id != ids[0]))
        )
    assert parents == {ids[0]}


async def test_a_job_deletes_the_middles_of_many_chains(worker_db: Any) -> None:
    count = 3000
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        levels: list[list[Check]] = []
        for level in range(3):
            row = [
                make_check(
                    agent_id=agent.id,
                    display_name=f"l{level}-{n}",
                    depends_on_check_id=levels[-1][n].id if levels else None,
                )
                for n in range(count)
            ]
            s.add_all(row)
            await s.flush()
            levels.append(row)
        tops, mids, lows = ([c.id for c in row] for row in levels)
        await s.commit()
    outcome = await _attempt(
        worker_db,
        lambda s: CheckCoreService.bulk_delete(s, mids, actor_is_admin=True),
        job=True,
    )
    assert outcome == "committed"
    async with worker_db() as s:
        rows = await s.execute(
            select(Check.id, Check.depends_on_check_id).where(Check.id.in_(lows))
        )
        assert {r.id: r.depends_on_check_id for r in rows} == dict(
            zip(lows, tops, strict=True)
        )


async def test_random_deletes_on_shared_agents_keep_every_survivor_placed(
    worker_db: Any,
) -> None:
    """Three deletes at once on a random forest over three agents: whatever
    commits, each survivor hangs under its nearest survivor above."""
    for seed in range(10):
        rng = random.Random(seed)
        async with worker_db() as s:
            agents = [make_agent() for _ in range(3)]
            s.add_all(agents)
            await s.flush()
            links = DependencyLinks({})
            rows = [
                make_check(agent_id=rng.choice(agents).id, display_name=f"n{n}")
                for n in range(14)
            ]
            s.add_all(rows)
            await s.flush()
            rng.shuffle(rows)
            for at, row in enumerate(rows[1:], 1):
                parent = rng.choice(rows[max(0, at - 3) : at])
                if links.refusal(row.id, parent.id) is None:
                    links.link(row.id, parent.id)
                    row.depends_on_check_id = parent.id
                    await s.flush()
            ids = [r.id for r in rows]
            doomed_agent = agents[0].id
            await s.commit()
        bulk = rng.sample(ids, 4)
        singles = rng.sample(ids, 2)
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                _attempt(
                    worker_db,
                    lambda s, b=bulk: CheckCoreService.bulk_delete(
                        s, b, actor_is_admin=True
                    ),
                    job=True,
                ),
                _attempt(
                    worker_db,
                    lambda s, a=doomed_agent: AgentCoreService.delete_agent(
                        s, a, actor_is_admin=True
                    ),
                    job=True,
                ),
                *(
                    _attempt(
                        worker_db,
                        lambda s, i=i: CheckCoreService.delete_check(s, i),
                        job=False,
                    )
                    for i in singles
                ),
            ),
            90,
        )
        assert set(outcomes) <= {"committed", "busy", "gone"}, (seed, outcomes)
        async with worker_db() as s:
            now = {
                r.id: r.depends_on_check_id
                for r in await s.execute(
                    select(Check.id, Check.depends_on_check_id).where(Check.id.in_(ids))
                )
            }
        for check_id, parent in now.items():
            stays = [a for a in links.ancestors(check_id) if a in now]
            assert parent == (stays[0] if stays else None), (seed, outcomes)
