"""A deleted check's dependents move up to the nearest check above it that stays, by
every path that deletes a check, and a chain is never longer or looped for it."""

from __future__ import annotations

import asyncio
import itertools
import random
from collections.abc import Awaitable, Callable, Collection
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.core.dependency_chain import (
    MAX_DEPENDENCY_CHAIN,
    DependencyLinks,
    told_moves,
)
from app.core.exceptions import CheckBusyException
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.cleanup_core_service import delete_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

Write = Callable[[AsyncSession], Awaitable[Any]]


# ── The rule itself ──────────────────────────────────────────────────────────


@pytest.mark.unit
def test_a_move_up_never_lengthens_a_chain_nor_closes_a_loop() -> None:
    """Any forest within the limit, any part of it deleted, in one go or one by one
    in any order: the same links, valid, and each check keeps its order."""
    rng = random.Random(691)
    for _ in range(300):
        ids = [uuid4() for _ in range(14)]
        links = DependencyLinks({})
        for child in ids:
            parent = rng.choice(ids)
            if links.refusal(child, parent) is None:
                links.link(child, parent)
        gone = set(rng.sample(ids, rng.randrange(1, 10)))
        up = links.moved_up(gone)
        before = {i: links.ancestors(i) for i in ids}

        for child in ids:
            assert (child in up) == (
                child not in gone and links.parent(child) in gone
            ), child
        after = DependencyLinks(
            {
                i: parent
                for i in ids
                if i not in gone and (parent := up.get(i, links.parent(i))) is not None
            }
        )
        for check in set(ids) - gone:
            assert after.ancestors(check) == [a for a in before[check] if a not in gone]
            assert len(after.ancestors(check)) < MAX_DEPENDENCY_CHAIN

        order = list(gone)
        rng.shuffle(order)
        for each in order:
            for child, parent in links.moved_up([each]).items():
                if parent is None:
                    links.cut(child)
                else:
                    links.link(child, parent)
            links.cut(each)
        assert {i: links.parent(i) for i in ids if i not in gone} == {
            i: after.parent(i) for i in ids if i not in gone
        }


@pytest.mark.unit
def test_a_loop_stored_by_hand_ends_and_moves_nothing_to_what_goes() -> None:
    a, b, c = (uuid4() for _ in range(3))
    links = DependencyLinks({a: b, b: a, c: a})
    assert links.moved_up([a, b]) == {c: None}
    assert links.moved_up([a]) == {b: None, c: b}


@pytest.mark.unit
def test_what_a_confirmation_says() -> None:
    assert told_moves([]) is None
    assert told_moves([("switch", 3)]) == "Dependents that move up: 3 to 'switch'."
    assert told_moves([(None, 2)]) == "Dependents left with no parent: 2."
    assert told_moves(
        [("a", 1), ("b", 5), ("c", 2), ("d", 1), ("e", 1), (None, 4)]
    ) == (
        "Dependents that move up: 5 to 'b', 2 to 'c', 1 to 'a', 2 to 2 others. "
        "Dependents left with no parent: 4."
    )


# ── Every path ───────────────────────────────────────────────────────────────


async def _chain(db: AsyncSession, length: int) -> list[UUID]:
    """A chain, top first, each check on an agent of its own."""
    ids: list[UUID] = []
    for n in range(length):
        agent = make_agent()
        db.add(agent)
        await db.flush()
        check = make_check(
            agent_id=agent.id,
            display_name=f"level-{n}",
            depends_on_check_id=ids[-1] if ids else None,
        )
        db.add(check)
        await db.flush()
        ids.append(check.id)
    return ids


async def _parents(db: AsyncSession, ids: Collection[UUID]) -> dict[UUID, UUID | None]:
    rows = await db.execute(
        select(Check.id, Check.depends_on_check_id).where(Check.id.in_(ids))
    )
    return {row.id: row.depends_on_check_id for row in rows}


async def _owners(db: AsyncSession, ids: Collection[UUID]) -> list[UUID]:
    return list(await db.scalars(select(Check.agent_id).where(Check.id.in_(ids))))


async def _one_by_one(db: AsyncSession, ids: list[UUID]) -> None:
    for check_id in ids:
        await CheckCoreService.delete_check(db, check_id)


async def _bulk(db: AsyncSession, ids: list[UUID]) -> None:
    result = await CheckCoreService.bulk_delete(db, ids, actor_is_admin=False)
    assert result["failure_count"] == 0, result


async def _agents(db: AsyncSession, ids: list[UUID]) -> None:
    for agent_id in await _owners(db, ids):
        await AgentCoreService.delete_agent(db, agent_id, actor_is_admin=False)


async def _stale(db: AsyncSession, ids: list[UUID]) -> None:
    for agent_id in await _owners(db, ids):
        agent = await db.get_one(Agent, agent_id)
        agent.last_seen = utc_now() - timedelta(days=90)
        agent.approval_status = "active"
    await db.flush()
    assert await delete_stale_agents(db, utc_now() - timedelta(days=60)) == len(ids)


@pytest.mark.integration
@pytest.mark.parametrize("path", [_one_by_one, _bulk, _agents, _stale])
@pytest.mark.parametrize(
    ("gone", "left"),
    [
        ([1], {0: None, 2: 0, 3: 2, 4: 3}),
        ([2, 1], {0: None, 3: 0, 4: 3}),
        ([1, 3], {0: None, 2: 0, 4: 2}),
        ([3, 1, 2], {0: None, 4: 0}),
        ([0], {1: None, 2: 1, 3: 2, 4: 3}),
        ([0, 1], {2: None, 3: 2, 4: 3}),
        ([4], {0: None, 1: 0, 2: 1, 3: 2}),
    ],
    ids=["middle", "two", "two-apart", "three", "top", "top-two", "bottom"],
)
async def test_dependents_go_to_the_nearest_check_that_stays(
    db: AsyncSession,
    path: Callable[[AsyncSession, list[UUID]], Awaitable[None]],
    gone: list[int],
    left: dict[int, int | None],
) -> None:
    ids = await _chain(db, 5)

    await path(db, [ids[n] for n in gone])

    assert await _parents(db, ids) == {
        ids[n]: None if parent is None else ids[parent] for n, parent in left.items()
    }


@pytest.mark.integration
async def test_an_agent_that_owns_the_middle_and_the_bottom(db: AsyncSession) -> None:
    """Its own checks go with it; the one of another agent under them moves."""
    ids = await _chain(db, 5)
    owner = (await db.get_one(Check, ids[1])).agent_id
    for n in (2, 4):
        (await db.get_one(Check, ids[n])).agent_id = owner
    await db.flush()

    await AgentCoreService.delete_agent(db, owner, actor_is_admin=False)

    assert await _parents(db, ids) == {ids[0]: None, ids[3]: ids[0]}


@pytest.mark.integration
async def test_an_editor_deletes_a_plain_check_above_a_synthetic_one(
    db: AsyncSession,
) -> None:
    for path in (_one_by_one, _bulk, _agents):
        ids = await _chain(db, 3)
        script = await db.get_one(Check, ids[2])
        script.check_type = "synthetic"
        await db.flush()
        await path(db, [ids[1]])
        assert await _parents(db, ids) == {ids[0]: None, ids[2]: ids[0]}


@pytest.mark.integration
async def test_a_synthetic_check_an_editors_bulk_delete_spares_gets_the_dependents(
    db: AsyncSession,
) -> None:
    ids = await _chain(db, 4)
    (await db.get_one(Check, ids[1])).check_type = "synthetic"
    await db.flush()

    result = await CheckCoreService.bulk_delete(db, ids[:3], actor_is_admin=False)

    assert (result["success_count"], result["failure_count"]) == (2, 1)
    assert result["moved_up"] == 1
    assert await _parents(db, ids) == {ids[1]: None, ids[3]: ids[1]}


@pytest.mark.integration
async def test_a_delete_that_is_not_ours_leaves_no_dangling_link(
    db: AsyncSession,
) -> None:
    ids = await _chain(db, 3)
    await db.execute(delete(Check).where(Check.id == ids[1]))
    assert await _parents(db, ids) == {ids[0]: None, ids[2]: None}


# ── Beside another write ─────────────────────────────────────────────────────


async def _committed(worker_db: Any, build: Write) -> Any:
    async with worker_db() as s:
        built = await build(s)
        await s.commit()
        return built


async def _attempt(worker_db: Any, write: Write, *, job: bool = False) -> str:
    async with worker_db() as s:
        await s.execute(text(f"SET LOCAL statement_timeout = {0 if job else 5000}"))
        try:
            await write(s)
            await s.commit()
            return "committed"
        except CheckBusyException:
            await s.rollback()
            return "busy"


async def _beside(worker_db: Any, first: Write, second: Write) -> str:
    """`first` writes and stays open while `second` starts, then commits; how the
    second ended."""
    async with worker_db() as s:
        await first(s)
        task = asyncio.create_task(_attempt(worker_db, second))
        await asyncio.wait({task}, timeout=1)
        await s.commit()
    return await asyncio.wait_for(task, 30)


def _edit(child: UUID, parent: UUID | None) -> Write:
    async def write(s: AsyncSession) -> None:
        await CheckCoreService.update_check(
            s, child, CheckUpdate(depends_on_check_id=parent)
        )

    return write


@pytest.mark.integration
@pytest.mark.parametrize("path", [_one_by_one, _bulk, _agents])
async def test_a_dependent_moved_elsewhere_meanwhile_stays_where_it_was_put(
    worker_db: Any, path: Callable[[AsyncSession, list[UUID]], Awaitable[None]]
) -> None:
    ids = await _committed(worker_db, lambda s: _chain(s, 4))
    other = (await _committed(worker_db, lambda s: _chain(s, 1)))[0]

    outcome = await _beside(
        worker_db, _edit(ids[2], other), lambda s: path(s, [ids[1]])
    )

    assert outcome == "committed"
    async with worker_db() as s:
        assert await _parents(s, ids) == {
            ids[0]: None,
            ids[2]: other,
            ids[3]: ids[2],
        }


@pytest.mark.integration
@pytest.mark.parametrize("path", [_one_by_one, _bulk, _agents])
async def test_a_check_pointed_elsewhere_while_it_is_deleted(
    worker_db: Any, path: Callable[[AsyncSession, list[UUID]], Awaitable[None]]
) -> None:
    """The middle is moved to another chain as it is deleted: its dependents go to
    the parent it was given, or the delete is to be sent again and changed nothing."""
    ids = await _committed(worker_db, lambda s: _chain(s, 3))
    other = (await _committed(worker_db, lambda s: _chain(s, 1)))[0]

    outcome = await _beside(
        worker_db, _edit(ids[1], other), lambda s: path(s, [ids[1]])
    )

    async with worker_db() as s:
        parents = await _parents(s, ids)
    if outcome == "committed":
        assert parents == {ids[0]: None, ids[2]: other}
    else:
        assert outcome == "busy"
        assert parents == {ids[0]: None, ids[1]: other, ids[2]: ids[1]}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("one", "two"),
    list(itertools.product([_one_by_one, _bulk, _agents], repeat=2)),
)
@pytest.mark.parametrize("top_first", [True, False])
async def test_two_deletes_that_meet_in_one_chain(
    worker_db: Any, one: Any, two: Any, top_first: bool
) -> None:
    ids = await _committed(worker_db, lambda s: _chain(s, 4))
    first, second = (ids[1], ids[2]) if top_first else (ids[2], ids[1])

    outcome = await _beside(
        worker_db, lambda s: one(s, [first]), lambda s: two(s, [second])
    )

    async with worker_db() as s:
        parents = await _parents(s, ids)
    if outcome == "committed":
        assert parents == {ids[0]: None, ids[3]: ids[0]}
    else:
        assert outcome == "busy"
        assert parents == {ids[0]: None, second: ids[0], ids[3]: second}


@pytest.mark.integration
async def test_everything_at_once_ends_with_valid_chains(worker_db: Any) -> None:
    """Deletes by every path, edits and imports on two chains, started together:
    nothing deadlocks, nothing dangles, and no check is left without a parent that
    had one above it that stayed."""
    for seed in range(12):
        rng = random.Random(seed)
        ids = await _committed(worker_db, lambda s: _chain(s, 6))
        others = await _committed(worker_db, lambda s: _chain(s, 2))
        async with worker_db() as s:
            importer = (await _owners(s, [others[1]]))[0]
        gone = [ids[1], ids[2], ids[4]]
        writes: list[tuple[Write, bool]] = [
            (lambda s, i=gone[0]: _one_by_one(s, [i]), False),
            (lambda s, i=gone[1]: _bulk(s, [i]), True),
            (lambda s, i=gone[2]: _agents(s, [i]), True),
            (_edit(others[0], ids[5]), False),
            (_edit(ids[3], ids[0]), False),
            (
                lambda s, p=ids[3], n=f"imported-{seed}", a=importer: (
                    CheckTransferCoreService.bulk_import_checks(
                        s,
                        a,
                        [
                            {
                                "name": n,
                                "check_type": "ping",
                                "target": "192.0.2.9",
                                "depends_on_check_id": str(p),
                            }
                        ],
                        overwrite=False,
                        actor_is_admin=True,
                    )
                ),
                True,
            ),
        ]
        rng.shuffle(writes)
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                *(_attempt(worker_db, write, job=job) for write, job in writes)
            ),
            60,
        )
        assert set(outcomes) <= {"committed", "busy"}, (seed, outcomes)
        async with worker_db() as s:
            parents = await _parents(s, list(await s.scalars(select(Check.id))))
        links = DependencyLinks({c: p for c, p in parents.items() if p})
        assert all(p is None or p in parents for p in parents.values())
        for check_id in parents:
            above = links.ancestors(check_id)
            assert check_id not in above and len(above) < MAX_DEPENDENCY_CHAIN
        assert links.ancestors(ids[5])[-1] == ids[0], (seed, outcomes)
        assert links.ancestors(ids[3])[-1] == ids[0], (seed, outcomes)


@pytest.mark.integration
async def test_a_request_waits_for_a_held_dependent_only_so_long(
    worker_db: Any,
) -> None:
    ids = await _committed(worker_db, lambda s: _chain(s, 3))
    async with worker_db() as holder, worker_db() as s:
        assert await CheckCRUD.hold_rows(holder, [ids[2]])
        await s.execute(text("SET LOCAL statement_timeout = 1000"))
        with pytest.raises(CheckBusyException):
            await CheckCoreService.delete_check(s, ids[1])


@pytest.mark.integration
async def test_the_confirmation_says_what_the_delete_does(db: AsyncSession) -> None:
    ids = await _chain(db, 4)
    owner = (await _owners(db, [ids[1]]))[0]
    said = "Dependents that move up: 1 to 'level-0'."
    told = CheckDependencyCoreService.told_delete

    assert await told(db, check_ids=[ids[1]], actor_is_admin=False) == said
    assert await told(db, check_ids=ids[1:3], actor_is_admin=False) == said
    assert await told(db, agent_id=owner, actor_is_admin=False) == said
    assert await told(db, check_ids=[ids[3]], actor_is_admin=False) is None
    assert (
        await CheckDependencyCoreService.get_dependency_info(db, ids[1])
    ).on_delete == said
    (await db.get_one(Check, ids[1])).check_type = "synthetic"
    await db.flush()
    assert (
        await told(db, check_ids=ids[1:3], actor_is_admin=False)
        == "Dependents that move up: 1 to 'level-1'."
    )
    assert await told(db, check_ids=ids[1:3], actor_is_admin=True) == said
