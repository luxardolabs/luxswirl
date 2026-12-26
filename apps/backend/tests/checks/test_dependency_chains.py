"""A chain of dependencies never loops and never passes its limit, whichever path
or pair of writers makes it, and the pickers offer what a save takes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.dependency_chain import (
    MAX_DEPENDENCY_CHAIN,
    DependencyLinks,
    chain_refusal,
)
from app.core.exceptions import CheckBusyException, ValidationException
from app.crud.check_crud import CheckCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.main import app
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

Write = Callable[[AsyncSession], Awaitable[Any]]


# ── The rule itself ──────────────────────────────────────────────────────────


@pytest.mark.unit
def test_the_links_know_each_chain_up_and_down() -> None:
    switch, hypervisor, vm, service, other = (uuid4() for _ in range(5))
    links = DependencyLinks(
        {hypervisor: switch, vm: hypervisor, service: vm, other: hypervisor}
    )

    assert links.ancestors(service) == [vm, hypervisor, switch]
    assert links.ancestors(switch) == []
    assert (links.height(switch), links.height(service)) == (4, 1)
    assert links.descendants([hypervisor]) == {vm, service, other}
    assert "already" in str(links.refusal(switch, service))
    links.cut(vm)
    assert (links.height(switch), links.ancestors(service)) == (3, [vm])
    assert links.refusal(switch, service) is None


@pytest.mark.unit
def test_a_stored_loop_ends_every_walk() -> None:
    a, b, c = (uuid4() for _ in range(3))
    links = DependencyLinks({a: b, b: a, c: a})

    assert links.ancestors(c) == [a, b]
    assert links.ancestors(a) == [b]
    assert links.descendants([a]) == {a, b, c}
    assert links.height(a) <= MAX_DEPENDENCY_CHAIN + 1


@pytest.mark.unit
@pytest.mark.parametrize(("above", "height"), [(7, 1), (1, 7), (4, 4)])
def test_the_limit_counts_both_sides_of_a_new_link(above: int, height: int) -> None:
    up = [uuid4() for _ in range(above)]
    assert chain_refusal(uuid4(), up, height) is None
    assert "at most 8 checks" in str(chain_refusal(uuid4(), up, height + 1))


# ── Each path ────────────────────────────────────────────────────────────────


async def _chain(db: AsyncSession, length: int, *, agents: int = 2) -> list[UUID]:
    """A chain of `length` checks, top first, one agent after the other."""
    made = [make_agent() for _ in range(agents)]
    db.add_all(made)
    await db.flush()
    ids: list[UUID] = []
    for n in range(length):
        check = make_check(
            agent_id=made[n % agents].id,
            display_name=f"level-{n + 1}",
            depends_on_check_id=ids[-1] if ids else None,
        )
        db.add(check)
        await db.flush()
        ids.append(check.id)
    return ids


async def _free(db: AsyncSession, name: str) -> UUID:
    return (await _chain_named(db, [name]))[0]


async def _chain_named(db: AsyncSession, names: Sequence[str]) -> list[UUID]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    ids: list[UUID] = []
    for name in names:
        check = make_check(
            agent_id=agent.id,
            display_name=name,
            depends_on_check_id=ids[-1] if ids else None,
        )
        db.add(check)
        await db.flush()
        ids.append(check.id)
    return ids


async def _edit(db: AsyncSession, child: UUID, parent: UUID | None) -> Check:
    return await CheckCoreService.update_check(
        db, child, CheckUpdate(depends_on_check_id=parent), actor_is_admin=False
    )


async def _attach(db: AsyncSession, child: UUID, parent: UUID) -> Any:
    return await CheckDependencyCoreService.set_dependents(
        db, parent, [child], actor_is_admin=False, detachable=()
    )


@pytest.mark.integration
@pytest.mark.parametrize("path", [_edit, _attach], ids=["edit", "dependents"])
async def test_a_chain_grows_to_its_limit_and_no_further(
    db: AsyncSession, path: Callable[..., Awaitable[Any]]
) -> None:
    top = await _chain(db, 5)
    fits = await _chain_named(db, ["a1", "a2", "a3"])
    too_tall = await _chain_named(db, ["b1", "b2", "b3", "b4"])

    await path(db, fits[0], top[-1])
    assert await CheckDependencyCRUD.ancestor_ids(db, fits[-1]) == [
        *reversed(fits[:-1]),
        *reversed(top),
    ]
    with pytest.raises(ValidationException, match="at most 8 checks.* one of 9"):
        await path(db, too_tall[0], top[-1])


@pytest.mark.integration
async def test_a_create_and_a_clone_go_under_the_seventh_and_not_the_eighth(
    db: AsyncSession,
) -> None:
    chain = await _chain(db, 8)
    agent_id = (await db.get_one(Check, chain[0])).agent_id

    async def create(name: str, parent: UUID) -> Check:
        return await CheckCoreService.create_check(
            db,
            agent_id,
            CheckCreate(
                display_name=name,
                check_type="ping",
                target="192.0.2.1",
                depends_on_check_id=parent,
            ),
        )

    assert (await create("beside", chain[6])).depends_on_check_id == chain[6]
    with pytest.raises(ValidationException, match="at most 8 checks"):
        await create("below", chain[7])
    copy = await CheckCoreService.clone_check(
        db, chain[7], agent_id, CheckUpdate(display_name="copy")
    )
    assert copy.depends_on_check_id == chain[6]


@pytest.mark.integration
@pytest.mark.parametrize("path", [_edit, _attach], ids=["edit", "dependents"])
@pytest.mark.parametrize("bottom", [0, 1, 3])
async def test_a_loop_is_refused_however_long(
    db: AsyncSession, path: Callable[..., Awaitable[Any]], bottom: int
) -> None:
    chain = await _chain(db, 4)
    why = "depends on this one already" if bottom else "cannot depend on itself"
    with pytest.raises(ValidationException, match=why):
        await path(db, chain[0], chain[bottom])


@pytest.mark.integration
async def test_dependents_are_judged_on_the_chains_as_they_will_be(
    db: AsyncSession,
) -> None:
    """Two of one chain moved under a check together: the lower no longer hangs
    under the upper, so neither chain counts the other."""
    chain = await _chain(db, 8)
    gateway = await _free(db, "gateway")

    moved = await CheckDependencyCoreService.set_dependents(
        db, gateway, [chain[0], chain[1]], actor_is_admin=False
    )

    assert moved == (2, 0)
    assert await CheckDependencyCRUD.height(db, gateway) == MAX_DEPENDENCY_CHAIN


@pytest.mark.integration
async def test_a_deleted_middle_leaves_its_dependents_at_the_top(
    db: AsyncSession,
) -> None:
    chain = await _chain(db, 4)
    await CheckCoreService.delete_check(db, chain[1])
    db.expire_all()

    assert await CheckDependencyCRUD.ancestor_ids(db, chain[3]) == [chain[2]]


@pytest.mark.integration
async def test_the_pickers_offer_what_a_save_takes(db: AsyncSession) -> None:
    chain = await _chain(db, 6)
    pair = await _chain_named(db, ["pair-1", "pair-2"])
    triple = await _chain_named(db, ["triple-1", "triple-2", "triple-3"])
    every = [*chain, *pair, *triple]

    for own in (chain[2], pair[0], triple[0]):
        offered = {
            c.id
            for c in await CheckDependencyCoreService.list_eligible_parents(db, own)
        }
        below = {
            c.id
            for c in await CheckDependencyCoreService.list_potential_dependents(db, own)
        }
        for other in every:
            for child, parent, listed in (
                (own, other, other in offered),
                (other, own, other in below),
            ):
                try:
                    async with db.begin_nested() as savepoint:
                        await _edit(db, child, parent)
                        await savepoint.rollback()
                    taken = True
                except ValidationException:
                    taken = False
                db.expire_all()
                assert taken == listed, (every.index(child), every.index(parent))


@pytest.mark.integration
async def test_descendants_and_ancestors_for_whoever_asks(db: AsyncSession) -> None:
    chain = await _chain(db, 4)
    ancestors = await CheckDependencyCoreService.ancestors(db, chain[3])
    assert [check.id for check in ancestors] == [chain[2], chain[1], chain[0]]
    assert await CheckDependencyCoreService.descendant_ids(db, [chain[1]]) == set(
        chain[2:]
    )
    assert await CheckDependencyCoreService.descendant_ids(db, []) == set()


@pytest.mark.integration
async def test_a_loop_put_in_the_database_by_hand_ends_every_read(
    db: AsyncSession,
) -> None:
    chain = await _chain(db, 3)
    await db.execute(
        update(Check).where(Check.id == chain[0]).values(depends_on_check_id=chain[2])
    )
    db.expire_all()

    above = await CheckDependencyCRUD.ancestor_ids(db, chain[0])
    assert above == [chain[2], chain[1]]
    assert await CheckDependencyCRUD.descendant_ids(db, [chain[0]]) == set(chain)
    info = await CheckDependencyCoreService.get_dependency_info(db, chain[0])
    assert len(info.ancestors) == 2


@pytest.mark.integration
@pytest.mark.parametrize("path", [_edit, _attach], ids=["edit", "dependents"])
async def test_a_stored_loop_is_taken_apart_by_moving_a_check_out_of_it(
    db: AsyncSession, path: Callable[..., Awaitable[Any]]
) -> None:
    a, b = await _chain(db, 2)
    c = await _free(db, "c")
    await db.execute(update(Check).where(Check.id == a).values(depends_on_check_id=b))
    db.expire_all()

    offered = await CheckDependencyCoreService.list_eligible_parents(db, a)
    assert c in {check.id for check in offered}
    await path(db, a, c)
    assert await CheckDependencyCRUD.ancestor_ids(db, b) == [a, c]


# ── Two writers at once ──────────────────────────────────────────────────────


async def _committed(worker_db: Any, build: Callable[[AsyncSession], Any]) -> Any:
    async with worker_db() as s:
        built = await build(s)
        await s.commit()
        return built


async def _attempt(worker_db: Any, write: Write) -> str:
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 5000"))
        try:
            await write(s)
            await s.commit()
            return "committed"
        except Exception as exc:  # the outcome is what the test reports
            await s.rollback()
            return type(exc).__name__


async def _race(worker_db: Any, first: Write, second: Write) -> tuple[str, str]:
    """`first` writes and stays open; `second` runs beside it; then `first`
    commits. (Whether the second had ended by then, its outcome.)"""
    async with worker_db() as s:
        await first(s)
        task = asyncio.create_task(_attempt(worker_db, second))
        done, _ = await asyncio.wait({task}, timeout=1)
        await s.commit()
    return "finished" if done else "waited", await asyncio.wait_for(task, 30)


async def _longest(worker_db: Any) -> int:
    """The longest chain stored; a loop is longer than any limit."""
    async with worker_db() as s:
        links = await CheckDependencyCRUD.links(s)
        ids = list(await s.scalars(select(Check.id)))
    looped = any(check_id in links.ancestors(check_id) for check_id in ids)
    return 10**6 if looped else max(len(links.ancestors(i)) + 1 for i in ids)


@pytest.mark.integration
@pytest.mark.parametrize("second_path", [_edit, _attach], ids=["edit", "dependents"])
async def test_two_writes_that_share_no_check_never_close_a_loop(
    worker_db: Any, second_path: Callable[..., Awaitable[Any]]
) -> None:
    """Stored: b -> c and d -> a, each on an agent of its own. One write makes
    a -> b, the other c -> d."""
    d_a = await _committed(worker_db, lambda s: _chain_named(s, ["a", "d"]))
    c_b = await _committed(worker_db, lambda s: _chain_named(s, ["c", "b"]))
    a, d = d_a
    c, b = c_b

    outcome = await _race(
        worker_db, lambda s: _edit(s, a, b), lambda s: second_path(s, c, d)
    )

    assert outcome == ("waited", "ValidationException")
    assert await _longest(worker_db) == 4


@pytest.mark.integration
async def test_two_writes_that_share_no_check_never_pass_the_limit(
    worker_db: Any,
) -> None:
    """Three chains of 3: one write hangs the second under the first, the other
    the third under the second."""
    one, two, three = [
        await _committed(
            worker_db, lambda s, n=n: _chain_named(s, [f"{n}1", f"{n}2", f"{n}3"])
        )
        for n in "xyz"
    ]

    outcome = await _race(
        worker_db,
        lambda s: _edit(s, two[0], one[2]),
        lambda s: _edit(s, three[0], two[2]),
    )

    assert outcome == ("waited", "ValidationException")
    assert await _longest(worker_db) == 6


@pytest.mark.integration
async def test_a_create_waits_for_the_chain_its_parent_joins(worker_db: Any) -> None:
    long = await _committed(worker_db, lambda s: _chain(s, 7))
    parent = await _committed(worker_db, lambda s: _free(s, "parent"))
    async with worker_db() as s:
        agent_id = (await s.get_one(Check, parent)).agent_id

    async def create(s: AsyncSession) -> None:
        await CheckCoreService.create_check(
            s,
            agent_id,
            CheckCreate(
                display_name="below",
                check_type="ping",
                target="192.0.2.1",
                depends_on_check_id=parent,
            ),
        )

    outcome = await _race(worker_db, lambda s: _edit(s, parent, long[-1]), create)
    assert outcome == ("waited", "ValidationException")
    assert await _longest(worker_db) == MAX_DEPENDENCY_CHAIN


@pytest.mark.integration
async def test_a_link_beside_a_delete_of_either_agent_never_deadlocks(
    worker_db: Any,
) -> None:
    """A chain across two agents; its middle's agent is deleted while a check is
    hung under its bottom, in both orders."""
    for delete_first in (True, False):
        chain = await _committed(worker_db, lambda s: _chain(s, 4))
        other = await _committed(worker_db, lambda s: _free(s, "other"))
        async with worker_db() as s:
            agent_id = (await s.get_one(Check, chain[1])).agent_id

        async def delete(s: AsyncSession, agent_id: UUID = agent_id) -> None:
            await AgentCoreService.delete_agent(s, agent_id, actor_is_admin=True)

        async def link(
            s: AsyncSession, child: UUID = other, parent: UUID = chain[2]
        ) -> None:
            await _edit(s, child, parent)

        first, second = (delete, link) if delete_first else (link, delete)
        _, outcome = await _race(worker_db, first, second)
        assert outcome == "committed", delete_first
        async with worker_db() as s:
            left = set(await s.scalars(select(Check.id).where(Check.id.in_(chain))))
            assert left == {chain[0], chain[2]}
            assert (await s.get_one(Check, other)).depends_on_check_id == chain[2]


@pytest.mark.integration
async def test_many_writers_at_once_end_with_valid_chains(worker_db: Any) -> None:
    """Every check pointed at the next, in a ring, all at once."""
    ids = [
        await _committed(worker_db, lambda s, n=n: _free(s, f"ring-{n}"))
        for n in range(6)
    ]
    outcomes = await asyncio.wait_for(
        asyncio.gather(
            *(
                _attempt(
                    worker_db,
                    lambda s, n=n: _edit(s, ids[n], ids[(n + 1) % len(ids)]),
                )
                for n in range(len(ids))
            )
        ),
        60,
    )
    # One is refused, or is told to try again: the ring never closes.
    assert set(outcomes) <= {
        "committed",
        "ValidationException",
        "CheckBusyException",
    }, outcomes
    assert outcomes.count("ValidationException") <= 1
    assert await _longest(worker_db) <= len(ids)


@pytest.mark.integration
async def test_a_write_that_adds_no_link_waits_for_no_chain(worker_db: Any) -> None:
    chain = await _committed(worker_db, lambda s: _chain(s, 3))

    async def hold(s: AsyncSession) -> None:
        assert await CheckCRUD.hold_dependency_chains(s)

    async def resend(s: AsyncSession) -> None:
        """What the edit form posts: the parent the check has."""
        await CheckCoreService.update_check(
            s,
            chain[2],
            CheckUpdate(depends_on_check_id=chain[1], interval_seconds=77),
        )

    for write in (
        resend,
        lambda s: _edit(s, chain[2], None),
        lambda s: CheckCoreService.delete_check(s, chain[1]),
    ):
        assert await _race(worker_db, hold, write) == ("finished", "committed")


@pytest.mark.integration
async def test_a_request_that_waits_too_long_is_told_to_try_again(
    worker_db: Any,
) -> None:
    a = await _committed(worker_db, lambda s: _free(s, "a"))
    b = await _committed(worker_db, lambda s: _free(s, "b"))
    async with worker_db() as holder, worker_db() as s:
        assert await CheckCRUD.hold_dependency_chains(holder)
        await s.execute(text("SET LOCAL statement_timeout = 1000"))
        with pytest.raises(CheckBusyException):
            await _edit(s, a, b)


@pytest.mark.integration
@pytest.mark.parametrize("write", ["create", "rename"])
async def test_a_name_an_import_is_taking_is_waited_for_before_the_chain_lock(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The import made a check `new` and is about to link; a request gives the same
    name to a check it also points at a parent. Holding the chain lock while it
    waits for the name, it would cross the import."""
    parent = await _committed(worker_db, lambda s: _free(s, "parent"))
    own = await _committed(worker_db, lambda s: _free(s, "own"))
    async with worker_db() as s:
        agent_id = (await s.get_one(Check, own)).agent_id
    made, linking = asyncio.Event(), asyncio.Event()
    real = CheckTransferCoreService._link_parents

    async def paused(*args: Any, **kwargs: Any) -> Any:
        made.set()
        await linking.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(CheckTransferCoreService, "_link_parents", paused)

    async def run_import() -> dict[str, Any]:
        async with worker_db() as s:
            done = await CheckTransferCoreService.bulk_import_checks(
                s,
                agent_id,
                [
                    {
                        "name": "new",
                        "check_type": "ping",
                        "target": "192.0.2.7",
                        "depends_on_check_id": str(parent),
                    }
                ],
                False,
                actor_is_admin=True,
            )
            await s.commit()
            return done

    async def request(s: AsyncSession) -> None:
        if write == "create":
            await CheckCoreService.create_check(
                s,
                agent_id,
                CheckCreate(
                    display_name="new",
                    check_type="ping",
                    target="192.0.2.8",
                    depends_on_check_id=parent,
                ),
            )
        else:
            await CheckCoreService.update_check(
                s, own, CheckUpdate(display_name="new", depends_on_check_id=parent)
            )

    importing = asyncio.create_task(run_import())
    await asyncio.wait_for(made.wait(), 20)
    asking = asyncio.create_task(_attempt(worker_db, request))
    await asyncio.sleep(1)
    linking.set()
    done, asked = await asyncio.wait_for(asyncio.gather(importing, asking), 30)

    assert (done["created"], done["not_linked"]) == (1, [])
    assert asked == "CheckNameTakenException"


@pytest.mark.integration
async def test_a_large_import_does_not_keep_others_from_linking(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It writes its links in one flush, whatever their number, so what it holds the
    chain lock for is shorter than a request waits."""
    top = await _committed(worker_db, lambda s: _free(s, "top"))
    x = await _committed(worker_db, lambda s: _free(s, "x"))
    y = await _committed(worker_db, lambda s: _free(s, "y"))
    async with worker_db() as s:
        agent_id = (await s.get_one(Check, top)).agent_id
    linking = asyncio.Event()
    real = CheckTransferCoreService._link_parents

    async def seen(*args: Any, **kwargs: Any) -> Any:
        linking.set()
        return await real(*args, **kwargs)

    monkeypatch.setattr(CheckTransferCoreService, "_link_parents", seen)
    entries = [
        {
            "name": f"n{n}",
            "check_type": "ping",
            "target": "192.0.2.7",
            "depends_on": "top",
        }
        for n in range(1000)
    ]

    async def run_import() -> dict[str, Any]:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = 0"))
            done = await CheckTransferCoreService.bulk_import_checks(
                s, agent_id, entries, False, actor_is_admin=True
            )
            await s.commit()
            return done

    importing = asyncio.create_task(run_import())
    await asyncio.wait_for(linking.wait(), 300)
    await asyncio.sleep(0.05)
    asked = await _attempt(worker_db, lambda s: _edit(s, x, y))
    done = await asyncio.wait_for(importing, 300)

    assert (done["created"], done["not_linked"]) == (1000, [])
    assert asked == "committed"
    async with worker_db() as s:
        assert len(await CheckDependencyCRUD.descendant_ids(s, [top])) == 1000


@pytest.mark.integration
@pytest.mark.parametrize("fits", [True, False], ids=["control", "refused"])
async def test_a_refused_link_leaves_nothing_of_its_write(
    worker_db: Any, fits: bool
) -> None:
    """The check's row is written before its link is judged."""
    chain = await _committed(worker_db, lambda s: _chain(s, 8))
    own = await _committed(worker_db, lambda s: _free(s, "own"))
    async with worker_db() as s:
        agent_id = (await s.get_one(Check, own)).agent_id
        _, token = await make_mcp_token(s, "editor", ["*:*"])
        await s.commit()
    parent = str(chain[6 if fits else 7])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        edit = await client.patch(
            f"/api/v1/admin/checks/{own}",
            json={"display_name": "renamed", "depends_on_check_id": parent},
        )
        made = await client.post(
            "/api/v1/admin/checks",
            json={
                "agent_id": str(agent_id),
                "display_name": "made",
                "check_type": "ping",
                "target": "192.0.2.1",
                "depends_on_check_id": parent,
            },
        )
    statuses = (edit.status_code, made.status_code)
    assert statuses == ((200, 201) if fits else (422, 422)), (edit.text, made.text)
    async with worker_db() as s:
        names = await s.scalars(
            select(Check.display_name).where(Check.agent_id == agent_id)
        )
        assert set(names) == ({"renamed", "made"} if fits else {"own"})
