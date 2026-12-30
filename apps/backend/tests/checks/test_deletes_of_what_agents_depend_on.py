"""A job that deletes checks agents depend on goes through all of their results, which
can take minutes: it holds no other agent's row meanwhile, so each goes on heartbeating.
The delete of one check is a request's, which its statement timeout bounds: it moves the
agents in its own transaction."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alerts.test_silence_alerts import _agent, _check
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    SessionEndedException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.db import require_at_commit
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.cleanup_core_service import delete_stale_agents
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration
type Maker = async_sessionmaker[AsyncSession]
type Deletes = Callable[[AsyncSession, "Site"], Awaitable[object]]


class Site:
    """Two agents of other sites that depend on checks of `home`, one on a check with a
    router above it and one on a check with nothing above."""

    def __init__(self, home: Agent, link: Check, alone: Check, router: Check) -> None:
        self.home, self.link, self.alone, self.router = (
            home.id,
            link.id,
            alone.id,
            router.id,
        )
        self.under_link: UUID
        self.under_alone: UUID


async def _site(maker: Maker) -> Site:
    async with maker() as db:
        home = await _agent(db, last_seen=utc_now() - timedelta(days=60))
        router = await _check(
            db, await _agent(db), last_result_ago=None, display_name="router"
        )
        link = await _check(
            db, home, last_result_ago=None, depends_on_check_id=router.id
        )
        alone = await _check(db, home, last_result_ago=None)
        site = Site(home, link, alone, router)
        for name, parent in (("under_link", link), ("under_alone", alone)):
            agent = await _agent(db)
            agent.depends_on_check_id = parent.id
            setattr(site, name, agent.id)
        await db.commit()
    return site


async def _single(db: AsyncSession, site: Site) -> object:
    await CheckCoreService.delete_check(db, site.link)
    return await CheckCoreService.delete_check(db, site.alone)


async def _bulk(db: AsyncSession, site: Site) -> object:
    done = await CheckCoreService.bulk_delete(
        db, [site.link, site.alone], actor_is_admin=False
    )
    assert done["success_count"] == 2, done
    return done


async def _of_agent(db: AsyncSession, site: Site) -> object:
    await AgentCoreService.delete_agent(db, site.home, actor_is_admin=False)
    return None


async def _stale(db: AsyncSession, _: Site) -> object:
    assert await delete_stale_agents(db, utc_now() - timedelta(days=30)) == 1
    return None


PATHS: dict[str, tuple[Deletes, type, str]] = {
    "single": (_single, CheckCRUD, "delete_check"),
    "bulk": (_bulk, CheckCRUD, "bulk_delete_by_ids"),
    "agent": (_of_agent, AgentCRUD, "delete_agent"),
    "stale": (_stale, AgentCRUD, "delete_by_ids"),
}


# What runs as a job, for as long as it takes.
JOBS = [path for path in PATHS if path != "single"]


async def _parents(maker: Maker, site: Site) -> list[UUID | None]:
    async with maker() as db:
        return [
            (await db.get_one(Agent, each)).depends_on_check_id
            for each in (site.under_link, site.under_alone)
        ]


@pytest.mark.parametrize("path", JOBS)
async def test_the_agents_heartbeat_while_the_results_go(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    site = await _site(worker_db)
    delete, crud, cascade = PATHS[path]
    real = getattr(crud, cascade)
    heard: list[UUID] = []

    async def through_the_results(db: AsyncSession, *args: Any) -> Any:
        done = await real(db, *args)
        # The first statement of a heartbeat, while the delete holds what it holds.
        for agent_id in (site.under_link, site.under_alone):
            async with worker_db() as beside:
                await beside.execute(text("SET LOCAL statement_timeout = '1000ms'"))
                await AgentCRUD.lock_without_key(beside, agent_id)
                heard.append(agent_id)
        return done

    monkeypatch.setattr(crud, cascade, through_the_results)
    async with worker_db() as db:
        await delete(db, site)
        await db.commit()

    assert set(heard) == {site.under_link, site.under_alone}
    assert await _parents(worker_db, site) == [site.router, None]


@pytest.mark.parametrize("path", PATHS)
async def test_a_delete_that_fails_leaves_them_right_and_a_repeat_completes_it(
    worker_db: Maker, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    site = await _site(worker_db)
    delete, crud, cascade = PATHS[path]

    async def cut_off(_db: AsyncSession, *_: Any) -> Any:
        raise RuntimeError("the server stopped")

    with monkeypatch.context() as patched:
        patched.setattr(crud, cascade, cut_off)
        async with worker_db() as db:
            with pytest.raises(RuntimeError):
                await delete(db, site)
            await db.rollback()

    async with worker_db() as db:
        assert await db.get(Check, site.link) is not None
    link, alone = await _parents(worker_db, site)
    assert link == (site.link if path == "single" else site.router)
    assert alone in (None, site.alone)

    async with worker_db() as db:
        await delete(db, site)
        await db.commit()
    assert await _parents(worker_db, site) == [site.router, None]
    async with worker_db() as db:
        assert await db.get(Check, site.link) is None


async def _refused(_db: AsyncSession) -> None:
    raise SessionEndedException


@pytest.mark.parametrize("path", JOBS)
async def test_a_delete_whose_sign_in_has_ended_moves_no_agent(
    worker_db: Maker, path: str
) -> None:
    """The agents are moved in a session beside the request's, held to what let the
    request in as its own commit is."""
    site = await _site(worker_db)
    async with worker_db() as db:
        require_at_commit(db, uuid4(), _refused)
        with pytest.raises(SessionEndedException):
            await PATHS[path][0](db, site)
        await db.rollback()
    assert await _parents(worker_db, site) == [site.link, site.alone]


async def test_a_bulk_delete_writes_no_agent_before_it_has_moved_them(
    worker_db: Maker,
) -> None:
    """One of the agents it stamps, as the owner of a check it deletes, depends on
    another: with that write sent, the delete would wait for its own transaction."""
    async with worker_db() as db:
        home, away = await _agent(db), await _agent(db)
        link = await _check(db, home, last_result_ago=None)
        own = await _check(db, away, last_result_ago=None)
        away.depends_on_check_id = link.id
        await db.commit()
        ids, away_id = [link.id, own.id], away.id
    async with worker_db() as db:
        db.sync_session.autoflush = True
        done = await CheckCoreService.bulk_delete(db, ids, actor_is_admin=True)
        await db.commit()
    assert done["success_count"] == 2, done
    async with worker_db() as db:
        assert (await db.get_one(Agent, away_id)).depends_on_check_id is None


@pytest.mark.parametrize("path", ["single", "bulk"])
async def test_a_shared_check_whose_owner_depends_on_it(
    worker_db: Maker, path: str
) -> None:
    async with worker_db() as db:
        owner = await _agent(db, tags=["x"])
        await _agent(db, tags=["x"])
        own = await _check(
            db,
            owner,
            last_result_ago=None,
            assignment_mode="replicate",
            agent_selector={"tags": ["x"], "match_mode": "any"},
        )
        owner.depends_on_check_id = own.id
        await db.commit()
        check_id, owner_id = own.id, owner.id
    async with worker_db() as db:
        if path == "single":
            await CheckCoreService.delete_check(db, check_id, actor_is_admin=True)
        else:
            await CheckCoreService.bulk_delete(db, [check_id], actor_is_admin=True)
        await db.commit()
    async with worker_db() as db:
        assert (await db.get_one(Agent, owner_id)).depends_on_check_id is None
        assert await db.get(Check, check_id) is None


async def _at_once(*writes: Awaitable[object]) -> list[object]:
    """What each of these answers, sent together: done, or refused as busy or gone."""
    got = await asyncio.gather(*writes, return_exceptions=True)
    allowed = CheckBusyException | ValidationException
    assert all(g is None or isinstance(g, allowed) for g in got), got
    return got


async def test_a_check_and_the_one_its_agents_move_to_deleted_at_once(
    worker_db: Maker,
) -> None:
    done = 0
    for _ in range(6):
        async with worker_db() as db:
            home, away = await _agent(db), await _agent(db)
            top = await _check(db, home, last_result_ago=None)
            router = await _check(
                db, home, last_result_ago=None, depends_on_check_id=top.id
            )
            link = await _check(
                db, home, last_result_ago=None, depends_on_check_id=router.id
            )
            away.depends_on_check_id = link.id
            await db.commit()
            ids, away_id, top_id = [link.id, router.id], away.id, top.id

        async def remove(check_id: UUID) -> None:
            async with worker_db() as db:
                await CheckCoreService.delete_check(db, check_id)
                await db.commit()

        got = await _at_once(*map(remove, ids))
        done += got.count(None)
        if got == [None, None]:
            async with worker_db() as db:
                left = await db.get_one(Agent, away_id)
                assert left.depends_on_check_id == top_id
    assert done >= 6


@pytest.mark.parametrize("write", ["edit", "delete"])
async def test_an_agent_changed_while_the_check_it_depends_on_is_deleted(
    worker_db: Maker, write: str
) -> None:
    """An edit that names the check, from a form drawn before, or the agent's delete."""
    for turn in range(4):
        async with worker_db() as db:
            home, away = await _agent(db), await _agent(db)
            link = await _check(db, home, last_result_ago=None)
            own = await _check(db, away, last_result_ago=None)
            away.depends_on_check_id = link.id if turn % 2 else None
            home.depends_on_check_id = own.id
            await db.commit()
            link_id, away_id = link.id, away.id

        async def change(agent_id: UUID, parent: UUID) -> None:
            async with worker_db() as db:
                if write == "edit":
                    edit = AgentUpdate(tags=["edited"], depends_on_check_id=parent)
                    await AgentCoreService.update_agent(
                        db, agent_id, edit, actor_is_admin=True
                    )
                else:
                    await AgentCoreService.delete_agent(
                        db, agent_id, actor_is_admin=True
                    )
                await db.commit()

        async def remove(check_id: UUID) -> None:
            async with worker_db() as db:
                await CheckCoreService.delete_check(db, check_id)
                await db.commit()

        await _at_once(remove(link_id), change(away_id, link_id))


async def test_one_whose_agent_is_held_too_long_is_told_to_wait(
    worker_db: Maker,
) -> None:
    site = await _site(worker_db)
    async with worker_db() as holder:
        await AgentCRUD.lock(holder, site.under_link)
        async with worker_db() as db:
            with pytest.raises(CheckBusyException):
                await CheckCoreService.delete_check(db, site.link)
    assert await _parents(worker_db, site) == [site.link, site.alone]


async def test_two_deletes_whose_agents_depend_on_each_others_check(
    worker_db: Maker,
) -> None:
    for _ in range(8):
        async with worker_db() as db:
            one, two = await _agent(db), await _agent(db)
            of_one = await _check(db, one, last_result_ago=None)
            of_two = await _check(db, two, last_result_ago=None)
            one.depends_on_check_id, two.depends_on_check_id = of_two.id, of_one.id
            await db.commit()
            ids, agents = [of_one.id, of_two.id], [one.id, two.id]

        async def remove(check_id: UUID) -> None:
            async with worker_db() as db:
                await CheckCoreService.delete_check(db, check_id)
                await db.commit()

        await asyncio.gather(*map(remove, ids))
        async with worker_db() as db:
            for agent_id in agents:
                agent = await db.get_one(Agent, agent_id)
                assert agent.depends_on_check_id is None


async def test_a_cleanup_moves_the_agents_that_stay_and_not_those_that_go(
    db: AsyncSession,
) -> None:
    """Two stale agents depend on each other's check; one that stays though stale, as it
    owns a check a live agent runs, and a live one, depend on one of those."""
    old = utc_now() - timedelta(days=60)
    one, two = await _agent(db, last_seen=old), await _agent(db, last_seen=old)
    kept = await _agent(db, last_seen=old)
    live = await _agent(db, tags=["pool"])
    router = await _check(db, live, last_result_ago=None, display_name="router")
    of_one = await _check(db, one, last_result_ago=None)
    of_two = await _check(db, two, last_result_ago=None, depends_on_check_id=router.id)
    await _check(
        db,
        kept,
        last_result_ago=None,
        assignment_mode="replicate",
        agent_selector={"tags": ["pool"], "match_mode": "any"},
    )
    one.depends_on_check_id, two.depends_on_check_id = of_two.id, of_one.id
    live.depends_on_check_id = kept.depends_on_check_id = of_two.id
    await db.flush()
    assert await delete_stale_agents(db, utc_now() - timedelta(days=30)) == 2
    for each in (live, kept):
        await db.refresh(each)
        assert each.depends_on_check_id == router.id


async def test_an_agent_that_depends_on_a_check_it_owns_is_deleted(
    db: AsyncSession,
) -> None:
    one = await _agent(db, tags=["x"])
    await _agent(db, tags=["x"])
    own = await _check(
        db,
        one,
        last_result_ago=timedelta(seconds=5),
        assignment_mode="replicate",
        agent_selector={"tags": ["x"], "match_mode": "any"},
    )
    one.depends_on_check_id = own.id
    await db.flush()
    agent_id = one.id
    await AgentCoreService.delete_agent(db, agent_id, actor_is_admin=True)
    await db.flush()
    db.expire_all()
    assert await db.get(Agent, agent_id) is None
