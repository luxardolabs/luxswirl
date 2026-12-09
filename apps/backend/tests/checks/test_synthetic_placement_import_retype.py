"""An admin's overwrite import that retypes a check placed by selector to
synthetic holds the placement lock from its start, whether or not its entry
names the placement (replace leaves an unnamed one as it is), so the entry is
made rather than answered busy for want of the lock.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check

pytestmark = pytest.mark.integration

TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db, owner: UUID, **fields: Any) -> UUID:
    async with worker_db() as s:
        check = make_check(agent_id=owner, **fields)
        s.add(check)
        await s.commit()
        return check.id


async def _replicated_http(worker_db, owner: UUID) -> UUID:
    return await _check(
        worker_db,
        owner,
        display_name="probe",
        check_type="http",
        target=TARGET,
        assignment_mode="replicate",
        agent_selector={"tags": ["role:browser"]},
    )


def _entry(**extra: Any) -> dict[str, Any]:
    return {
        "name": "probe",
        "check_type": "synthetic",
        "target": TARGET,
        "script_code": SCRIPT,
        **extra,
    }


async def _import(worker_db, owner: UUID, entry: dict[str, Any]) -> dict[str, Any]:
    async with worker_db() as admin:
        result = await CheckTransferCoreService.bulk_import_checks(
            admin, owner, [entry], overwrite=True, actor_is_admin=True
        )
        await admin.commit()
        return result


async def test_an_import_naming_the_placement_retypes_a_replicate_check(
    worker_db,
):
    owner = await _agent(worker_db)
    await _replicated_http(worker_db, owner)
    result = await _import(
        worker_db,
        owner,
        _entry(assignment_mode="replicate", agent_selector={"tags": ["role:browser"]}),
    )
    assert result["updated"] == 1, result


async def test_an_import_not_naming_the_placement_retypes_a_replicate_check(worker_db):
    """The entry retypes an existing replicate http check to synthetic and
    does not name the placement: the import finds the overwritten check is
    placed by selector, takes the lock, and the entry is made."""
    owner = await _agent(worker_db)
    await _replicated_http(worker_db, owner)
    result = await _import(worker_db, owner, _entry())
    assert result["updated"] == 1, result
