"""The bulk tools take list_checks' filters in place of ids, with the count the caller
expects: any other count refuses the call, with nothing changed or queued."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _fleet(db: AsyncSession) -> tuple[UUID, list[UUID], UUID]:
    """An agent with three checks tagged `lab` and one tagged `prod`: the agent, the
    three (the first failing now) and the fourth."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    lab = [
        make_check(agent_id=agent.id, tags=["lab"], display_name=f"lab-{n}")
        for n in range(3)
    ]
    prod = make_check(agent_id=agent.id, tags=["prod"], display_name="prod-1")
    db.add_all([*lab, prod])
    await db.flush()
    db.add(make_check_result(check_id=lab[0].id, agent_id=agent.id, success=False))
    await db.flush()
    return agent.id, [check.id for check in lab], prod.id


async def _enabled(db: AsyncSession) -> set[UUID]:
    db.expire_all()
    return set(await db.scalars(select(Check.id).where(Check.enabled.is_(True))))


async def _jobs(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(MaintenanceJob)) or 0


async def _editor(db: AsyncSession) -> str:
    return (await make_mcp_token(db, "editor", ["checks:write"]))[1]


async def test_the_checks_a_filter_matches_are_disabled(db: AsyncSession) -> None:
    _, lab, prod = await _fleet(db)

    async with mcp_client(await _editor(db)) as mcp:
        done = await mcp.call(
            "bulk_disable_checks", {"filters": {"tag": "lab"}, "expected_count": 3}
        )

    assert (done["success_count"], done["failure_count"]) == (3, 0)
    assert await _enabled(db) == {prod}
    assert set(lab).isdisjoint(await _enabled(db))


async def test_each_filter_narrows_the_selection(db: AsyncSession) -> None:
    agent_id, lab, prod = await _fleet(db)
    everything = {*lab, prod}
    cases: list[tuple[dict[str, Any], set[UUID]]] = [
        ({"status": "down"}, {lab[0]}),
        ({"search": "prod"}, {prod}),
        ({"agent_id": str(agent_id), "check_type": "ping"}, everything),
    ]

    async with mcp_client(await _editor(db)) as mcp:
        for filters, chosen in cases:
            selection = {"filters": filters, "expected_count": len(chosen)}
            await mcp.call("bulk_disable_checks", selection)
            assert await _enabled(db) == everything - chosen, filters
            # By the agent alone: a disabled check has no health to match.
            await mcp.call(
                "bulk_enable_checks",
                {"filters": {"agent_id": str(agent_id)}, "expected_count": 4},
            )
            assert await _enabled(db) == everything, filters


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("bulk_enable_checks", {}),
        ("bulk_disable_checks", {}),
        ("bulk_update_checks", {"interval_seconds": 300}),
        ("bulk_delete_checks", {}),
    ],
)
async def test_another_count_changes_and_queues_nothing(
    db: AsyncSession, tool: str, extra: dict[str, Any]
) -> None:
    await _fleet(db)
    before = await _enabled(db)

    async with mcp_client(await _editor(db)) as mcp:
        refused = await mcp.refused(
            tool, {"filters": {"tag": "lab"}, "expected_count": 2, **extra}
        )

    assert "3" in refused
    assert "expected_count" in refused
    assert await _enabled(db) == before
    assert await _jobs(db) == 0


async def test_a_filtered_change_queues_the_checks_it_matched(
    db: AsyncSession,
) -> None:
    _, lab, _ = await _fleet(db)

    async with mcp_client(await _editor(db)) as mcp:
        job = await mcp.call(
            "bulk_update_checks",
            {
                "filters": {"tag": "lab"},
                "expected_count": 3,
                "interval_seconds": 300,
            },
        )

    stored = await db.get(MaintenanceJob, UUID(job["id"]))
    assert stored is not None
    assert set(stored.params["check_ids"]) == {str(check_id) for check_id in lab}
    assert stored.params["update_fields"] == {"interval_seconds": 300}


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({}, "check_ids"),
        ({"check_ids": []}, "check_ids"),
        ({"filters": {"tag": "lab"}}, "expected_count"),
        ({"filters": {"tag": "none"}, "expected_count": 0}, "expected_count"),
        ({"filters": {"tags": "lab"}, "expected_count": 3}, "tags"),
        ({"expected_count": 3}, "filters"),
    ],
    ids=["nothing", "no id", "no count", "nothing to do", "unknown", "count alone"],
)
async def test_a_selection_that_says_too_little_is_refused(
    db: AsyncSession, arguments: dict[str, Any], said: str
) -> None:
    await _fleet(db)
    before = await _enabled(db)

    async with mcp_client(await _editor(db)) as mcp:
        assert said in await mcp.refused("bulk_disable_checks", arguments)

    assert await _enabled(db) == before


async def test_ids_and_filters_are_not_mixed(db: AsyncSession) -> None:
    _, lab, _ = await _fleet(db)
    before = await _enabled(db)

    async with mcp_client(await _editor(db)) as mcp:
        refused = await mcp.refused(
            "bulk_disable_checks",
            {
                "check_ids": [str(lab[0])],
                "filters": {"tag": "lab"},
                "expected_count": 3,
            },
        )

    assert "check_ids" in refused
    assert await _enabled(db) == before


async def test_a_filter_reaching_a_synthetic_check_is_refused_to_an_editor(
    db: AsyncSession,
) -> None:
    agent_id, _, _ = await _fleet(db)
    db.add(make_check(agent_id=agent_id, check_type="synthetic", tags=["lab"]))
    await db.flush()
    before = await _enabled(db)

    async with mcp_client(await _editor(db)) as mcp:
        await mcp.refused(
            "bulk_disable_checks", {"filters": {"tag": "lab"}, "expected_count": 4}
        )

    assert await _enabled(db) == before
