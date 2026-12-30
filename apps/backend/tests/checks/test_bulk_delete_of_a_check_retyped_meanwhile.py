"""An editor's bulk delete whose middle check turns synthetic while it runs; and the
outage rule for a check deleted, or moved up, since the caller read it."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.parent_outage_core_service import ParentOutageCoreService
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import delete, select, text, update

pytestmark = pytest.mark.integration


async def _chain(worker_db: Any, length: int) -> list[Any]:
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        ids: list[Any] = []
        for n in range(length):
            check = make_check(
                agent_id=agent.id,
                display_name=f"l{n}",
                depends_on_check_id=ids[-1] if ids else None,
            )
            s.add(check)
            await s.flush()
            ids.append(check.id)
        await s.commit()
        return ids


@pytest.mark.parametrize("retyped", [None, 1, 2, 3])
async def test_a_check_retyped_while_the_job_runs(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, retyped: int | None
) -> None:
    ids = await _chain(worker_db, 6)
    real = CheckDependencyCoreService.hold_where_dependents_go

    async def then_retype(db: Any, deleted: Any) -> Any:
        found = await real(db, deleted)
        if retyped is not None:
            async with worker_db() as other:
                await other.execute(
                    update(Check)
                    .where(Check.id == ids[retyped])
                    .values(check_type="synthetic")
                )
                await other.commit()
        return found

    monkeypatch.setattr(
        CheckDependencyCoreService,
        "hold_where_dependents_go",
        staticmethod(then_retype),
    )
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        result = await CheckCoreService.bulk_delete(s, ids[1:4], actor_is_admin=False)
        await s.commit()
    stays = [i for n, i in enumerate(ids) if n in (0, 4, 5) or n == retyped]
    assert result["success_count"] == 6 - len(stays)
    async with worker_db() as s:
        rows = await s.execute(
            select(Check.id, Check.depends_on_check_id).where(Check.id.in_(ids))
        )
        now = {r.id: r.depends_on_check_id for r in rows}
    assert now == dict(zip(stays, [None, *stays[:-1]], strict=True))


async def test_the_outage_rule_on_a_parent_deleted_since(worker_db: Any) -> None:
    ids = await _chain(worker_db, 3)
    async with worker_db() as s:
        low = await s.get_one(Check, ids[2])
        for each, ok in ((ids[0], False), (ids[1], True), (ids[2], False)):
            s.add(make_check_result(check_id=each, agent_id=low.agent_id, success=ok))
        await s.commit()
    async with worker_db() as s:
        low = await s.get_one(Check, ids[2])
        result = await ParentOutageCoreService.of_result(
            s, low, await _latest(s, ids[2])
        )
        assert result is not None and result.check.id == ids[0]
        async with worker_db() as other:
            await CheckCoreService.delete_check(other, ids[1])
            await other.commit()
        result = await ParentOutageCoreService.of_result(
            s, low, await _latest(s, ids[2])
        )
        assert result is not None and result.told() == "parent check 'l0' is down"
        async with worker_db() as other:
            await other.execute(delete(Check).where(Check.id == ids[0]))
            await other.commit()
        assert (
            await ParentOutageCoreService.of_result(s, low, await _latest(s, ids[2]))
            is None
        )


async def _latest(s: Any, check_id: Any) -> Any:
    from app.models.check_result_model import CheckResult

    return (
        await s.scalars(select(CheckResult).where(CheckResult.check_id == check_id))
    ).first()
