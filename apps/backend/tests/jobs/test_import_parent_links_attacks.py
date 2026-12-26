"""An import's parents, linked by either import path, against entries that
never named one, chains, and an order the end state does not depend on."""

from __future__ import annotations

import json
from itertools import permutations
from uuid import UUID, uuid4

import pytest
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.models.check_model import Check
from app.models.enum_model import (
    ImportMode,
    MaintenanceJobKind,
    MaintenanceJobStatus,
)
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.import_export_schema import CheckExport
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check, make_user
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def _owner(maker) -> UUID:
    user = make_user(role="admin")
    async with maker() as s:
        s.add(user)
        await s.commit()
        return user.id


async def _agent(maker) -> UUID:
    agent = make_agent()
    async with maker() as s:
        s.add(agent)
        await s.commit()
        return agent.id


async def _checks(maker, agent_id: UUID) -> dict[str, Check]:
    async with maker() as s:
        rows = await s.scalars(select(Check).where(Check.agent_id == agent_id))
        return {c.display_name: c for c in rows}


async def _row(maker, job_id: UUID) -> MaintenanceJob:
    async with maker() as s:
        return (
            await s.execute(select(MaintenanceJob).where(MaintenanceJob.id == job_id))
        ).scalar_one()


async def _import_raw(maker, dst: UUID, checks: list[dict], mode: str) -> UUID:
    """The web upload's path: the entries as the file had them."""
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_IMPORT,
        target_id=None,
        params={"agent_id": str(dst), "mode": mode, "checks": checks},
        owner_id=await _owner(maker),
        status=MaintenanceJobStatus.QUEUED,
    )
    async with maker() as s:
        s.add(job)
        await s.commit()
    register_all()
    assert await process_next_job()
    return job.id


async def _import_api(maker, dst: UUID, checks: list[dict], mode: str) -> UUID:
    """The admin API's path: entries held to CheckExport, then enqueued."""
    owner = await _owner(maker)
    async with maker() as s:
        job = await CheckTransferCoreService.enqueue_import_checks(
            s,
            owner,
            dst,
            ImportMode(mode),
            [CheckExport.model_validate(c) for c in checks],
        )
        await s.commit()
    register_all()
    assert await process_next_job()
    return job.id


async def _with_parent(maker) -> tuple[UUID, UUID]:
    """An agent with `child` depending on `parent`; (agent, parent id)."""
    dst = await _agent(maker)
    parent = make_check(agent_id=dst, display_name="parent")
    async with maker() as s:
        s.add(parent)
        await s.flush()
        s.add(
            make_check(
                agent_id=dst, display_name="child", depends_on_check_id=parent.id
            )
        )
        await s.commit()
    return dst, parent.id


# An entry from an export made before depends_on was in it.
OLD_ENTRY = {"name": "child", "check_type": "ping", "target": "127.0.0.2"}


async def test_control_web_replace_with_an_older_entry_keeps_the_parent(
    worker_db,
) -> None:
    dst, parent_id = await _with_parent(worker_db)
    job_id = await _import_raw(worker_db, dst, [OLD_ENTRY], "replace")
    checks = await _checks(worker_db, dst)
    assert checks["child"].target == "127.0.0.2", (
        await _row(worker_db, job_id)
    ).progress
    assert checks["child"].depends_on_check_id == parent_id


async def test_api_replace_with_an_older_entry_keeps_the_parent(worker_db) -> None:
    """The admin API dumps every entry with depends_on: null, so an entry that
    never named a parent clears the one the check has."""
    dst, parent_id = await _with_parent(worker_db)
    job_id = await _import_api(worker_db, dst, [OLD_ENTRY], "replace")
    checks = await _checks(worker_db, dst)
    assert checks["child"].target == "127.0.0.2", (
        await _row(worker_db, job_id)
    ).progress
    assert checks["child"].depends_on_check_id == parent_id


SITE = ("switch", "hypervisor", "vm", "service")


def _chain(*names: str) -> list[dict]:
    """Entries each depending on the one before it, the first on nothing."""
    return [
        {
            "name": name,
            "check_type": "ping",
            "target": "127.0.0.1",
            "depends_on": names[place - 1] if place else None,
        }
        for place, name in enumerate(names)
    ]


async def _links(maker, agent_id: UUID) -> dict[str, str | None]:
    """What each of the agent's checks depends on, by name."""
    checks = await _checks(maker, agent_id)
    names = {check.id: name for name, check in checks.items()}
    return {
        name: names.get(check.depends_on_check_id) for name, check in checks.items()
    }


async def test_a_whole_chain_links_in_any_order_of_its_entries(worker_db) -> None:
    entries = _chain(*SITE)
    linked = {entry["name"]: entry["depends_on"] for entry in entries}
    for order in permutations(entries):
        dst = await _agent(worker_db)
        job_id = await _import_raw(worker_db, dst, list(order), "merge")
        progress = (await _row(worker_db, job_id)).progress
        assert await _links(worker_db, dst) == linked, progress
        assert progress["parent_not_linked_count"] == 0, progress


async def test_a_replace_turns_a_chain_round_in_any_order(worker_db) -> None:
    """The agent has a chain; the file has the same checks the other way up."""
    entries = _chain(*reversed(SITE))
    linked = {entry["name"]: entry["depends_on"] for entry in entries}
    for order in permutations(entries):
        dst = await _agent(worker_db)
        await _import_raw(worker_db, dst, _chain(*SITE), "merge")
        job_id = await _import_raw(worker_db, dst, list(order), "replace")
        progress = (await _row(worker_db, job_id)).progress
        assert await _links(worker_db, dst) == linked, progress
        assert (progress["updated"], progress["parent_not_linked"]) == (4, [])


async def test_a_chain_past_the_limit_is_made_and_its_ninth_not_linked(
    worker_db,
) -> None:
    dst = await _agent(worker_db)
    names = [f"level-{n}" for n in range(1, 10)]
    job_id = await _import_raw(worker_db, dst, _chain(*names), "merge")
    job = await _row(worker_db, job_id)
    links = await _links(worker_db, dst)
    assert links["level-8"] == "level-7", job.progress
    assert links["level-9"] is None, job.progress
    assert job.status == "done"
    assert (job.progress["created"], job.progress["failure_count"]) == (9, 0)
    (told,) = job.progress["parent_not_linked"]
    assert told.startswith("level-9: ") and "at most 8 checks" in told


async def test_a_loop_in_the_file_leaves_one_link_out(worker_db) -> None:
    dst = await _agent(worker_db)
    entries = _chain("a", "b", "c")
    entries[0]["depends_on"] = "c"
    job_id = await _import_raw(worker_db, dst, entries, "merge")
    progress = (await _row(worker_db, job_id)).progress
    links = await _links(worker_db, dst)
    assert list(links.values()).count(None) == 1, progress
    assert progress["parent_not_linked_count"] == 1, progress


async def test_an_entry_with_no_such_parent_decides_nothing_for_the_others(
    worker_db,
) -> None:
    """`service` is under `vm`. The file points it at a check that is nowhere, and
    `vm` at it: `service` keeps its parent, so `vm` cannot go under it."""
    nobody = str(uuid4())
    entries = [
        {**_chain("service")[0], "depends_on": None, "depends_on_check_id": nobody},
        {**_chain("vm")[0], "depends_on": "service"},
    ]
    for order in permutations(entries):
        dst = await _agent(worker_db)
        await _import_raw(worker_db, dst, _chain(*SITE), "merge")
        job_id = await _import_raw(worker_db, dst, list(order), "replace")
        progress = (await _row(worker_db, job_id)).progress
        links = await _links(worker_db, dst)
        assert (links["service"], links["vm"]) == ("vm", "hypervisor"), progress
        assert progress["parent_not_linked_count"] == 2, progress


async def test_an_entry_refused_for_length_does_not_undo_another(worker_db) -> None:
    """`a` is under `b`. The file puts `a` under the eighth of a chain, which is
    refused, and `b` under `a`, which is not: in either order `b` moves, and `a`
    cannot have it back."""
    eight = _chain(*(f"level-{n}" for n in range(1, 9)))
    entries = [
        {**_chain("a")[0], "depends_on": "level-8"},
        {**_chain("b")[0], "depends_on": "a"},
    ]
    for order in permutations(entries):
        dst = await _agent(worker_db)
        await _import_raw(worker_db, dst, [*eight, *_chain("b", "a")], "merge")
        job_id = await _import_raw(worker_db, dst, list(order), "replace")
        progress = (await _row(worker_db, job_id)).progress
        links = await _links(worker_db, dst)
        assert (links["a"], links["b"]) == (None, "a"), progress
        (told,) = progress["parent_not_linked"]
        assert told.startswith("a: ") and told.endswith("; it depends on nothing")


async def test_an_entry_refused_its_parent_keeps_the_one_it_had(worker_db) -> None:
    """`vm` is under `hypervisor`; the file points it at its own service, at a check
    nobody has, and at itself."""
    for wrong, why in (
        ("service", "depends on this one already"),
        ("nowhere", "does not have"),
        ("vm", "cannot depend on itself"),
    ):
        dst = await _agent(worker_db)
        await _import_raw(worker_db, dst, _chain(*SITE), "merge")
        entry = {**_chain("vm")[0], "depends_on": wrong}
        job_id = await _import_raw(worker_db, dst, [entry], "replace")
        progress = (await _row(worker_db, job_id)).progress
        assert (await _links(worker_db, dst))["vm"] == "hypervisor", progress
        (told,) = progress["parent_not_linked"]
        assert why in told and told.endswith("; it keeps the parent it had"), told
        assert progress["updated"] == 1


async def test_a_parent_of_another_agent_by_id_joins_its_chain(worker_db) -> None:
    far = await _agent(worker_db)
    await _import_raw(worker_db, far, _chain("isp", "router"), "merge")
    router = (await _checks(worker_db, far))["router"]
    dst = await _agent(worker_db)
    entries = _chain(*SITE)
    del entries[0]["depends_on"]
    entries[0]["depends_on_check_id"] = str(router.id)
    job_id = await _import_api(worker_db, dst, entries, "merge")
    progress = (await _row(worker_db, job_id)).progress
    checks = await _checks(worker_db, dst)
    assert checks["switch"].depends_on_check_id == router.id, progress
    async with worker_db() as s:
        above = await CheckDependencyCoreService.ancestors(s, checks["service"].id)
    assert [check.display_name for check in above] == [
        "vm",
        "hypervisor",
        "switch",
        "router",
        "isp",
    ]


async def test_control_import_links_two_checks_to_one_parent(worker_db) -> None:
    dst = await _agent(worker_db)
    entries = [
        {"name": "a", "check_type": "ping", "target": "127.0.0.1", "depends_on": "c"},
        {"name": "b", "check_type": "ping", "target": "127.0.0.1", "depends_on": "c"},
        {"name": "c", "check_type": "ping", "target": "127.0.0.1"},
    ]
    job_id = await _import_raw(worker_db, dst, entries, "merge")
    checks = await _checks(worker_db, dst)
    progress = (await _row(worker_db, job_id)).progress
    assert checks["a"].depends_on_check_id == checks["c"].id, progress
    assert checks["b"].depends_on_check_id == checks["c"].id, progress


async def test_replace_relink_does_not_depend_on_entry_order(worker_db) -> None:
    """The agent has b -> p. The file says b has no parent and a depends on b:
    a valid end state whatever the entries' order."""
    dst = await _agent(worker_db)
    p = make_check(agent_id=dst, display_name="p")
    async with worker_db() as s:
        s.add(p)
        await s.flush()
        s.add(make_check(agent_id=dst, display_name="b", depends_on_check_id=p.id))
        await s.commit()
    entries = [
        {"name": "a", "check_type": "ping", "target": "127.0.0.1", "depends_on": "b"},
        {"name": "b", "check_type": "ping", "target": "127.0.0.1", "depends_on": None},
        {"name": "p", "check_type": "ping", "target": "127.0.0.1", "depends_on": None},
    ]
    job_id = await _import_raw(worker_db, dst, entries, "replace")
    checks = await _checks(worker_db, dst)
    progress = (await _row(worker_db, job_id)).progress
    assert checks["b"].depends_on_check_id is None, progress
    assert checks["a"].depends_on_check_id == checks["b"].id, progress


async def test_a_failed_update_does_not_break_another_entry_s_link(
    worker_db,
) -> None:
    """Entry `p` (an existing check) fails in the database; entry `c` names
    `p` as its parent. `p` still exists, so `c` should be linked to it."""
    dst = await _agent(worker_db)
    async with worker_db() as s:
        s.add(make_check(agent_id=dst, display_name="p"))
        await s.commit()
    entries = [
        # description is String(1000): the update fails at flush, after the
        # check was changed in the session.
        {
            "name": "p",
            "check_type": "ping",
            "target": "127.0.0.1",
            "description": "x" * 2000,
        },
        {"name": "c", "check_type": "ping", "target": "127.0.0.1", "depends_on": "p"},
    ]
    job_id = await _import_raw(worker_db, dst, entries, "replace")
    checks = await _checks(worker_db, dst)
    progress = (await _row(worker_db, job_id)).progress
    assert checks["c"].depends_on_check_id == checks["p"].id, json.dumps(progress)


async def test_control_link_without_a_failed_update(worker_db) -> None:
    dst = await _agent(worker_db)
    async with worker_db() as s:
        s.add(make_check(agent_id=dst, display_name="p"))
        await s.commit()
    entries = [
        {"name": "p", "check_type": "ping", "target": "127.0.0.1", "description": "ok"},
        {"name": "c", "check_type": "ping", "target": "127.0.0.1", "depends_on": "p"},
    ]
    job_id = await _import_raw(worker_db, dst, entries, "replace")
    checks = await _checks(worker_db, dst)
    progress = (await _row(worker_db, job_id)).progress
    assert checks["c"].depends_on_check_id == checks["p"].id, json.dumps(progress)
