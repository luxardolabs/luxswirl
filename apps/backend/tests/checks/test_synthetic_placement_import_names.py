"""An overwrite import holds the placement lock for every synthetic entry
that retypes a check placed by selector: under the entry's name as the import
reads it (stripped, as `CheckExport` strips it), and for a check an earlier
entry of the same file makes placed by selector. Each entry is made rather
than answered busy for want of the lock.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.schemas.import_export_schema import CheckExport
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from pydantic import ValidationError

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


async def _replicated_http(worker_db, owner: UUID, name: str = "probe") -> UUID:
    async with worker_db() as s:
        check = make_check(
            agent_id=owner,
            display_name=name,
            check_type="http",
            target=TARGET,
            assignment_mode="replicate",
            agent_selector={"tags": ["role:browser"]},
        )
        s.add(check)
        await s.commit()
        return check.id


async def _import(worker_db, owner: UUID, entries: list[dict[str, Any]]):
    async with worker_db() as admin:
        result = await CheckTransferCoreService.bulk_import_checks(
            admin, owner, entries, overwrite=True, actor_is_admin=True
        )
        await admin.commit()
        return result


def _synthetic(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "check_type": "synthetic",
        "target": TARGET,
        "script_code": SCRIPT,
        **extra,
    }


async def test_an_import_under_the_exact_name_retypes_a_replicate_check(worker_db):
    owner = await _agent(worker_db)
    await _replicated_http(worker_db, owner)
    result = await _import(worker_db, owner, [_synthetic("probe")])
    assert result["updated"] == 1, result


async def test_an_import_under_a_padded_name_retypes_a_replicate_check(worker_db):
    """CheckExport strips the name, so " probe " overwrites the stored
    "probe": the import looks the name up as it reads it, takes the lock, and
    the retype is made."""
    owner = await _agent(worker_db)
    await _replicated_http(worker_db, owner)
    result = await _import(worker_db, owner, [_synthetic(" probe ")])
    assert result["updated"] == 1, result


async def test_an_import_retypes_a_replicate_check_made_earlier_in_its_file(worker_db):
    """The first entry makes a replicate http check and the second retypes it
    to synthetic: the file's entry placed by selector takes the lock."""
    owner = await _agent(worker_db)
    result = await _import(
        worker_db,
        owner,
        [
            {
                "name": "probe",
                "check_type": "http",
                "target": TARGET,
                "assignment_mode": "replicate",
                "agent_selector": {"tags": ["role:browser"]},
            },
            _synthetic("probe"),
        ],
    )
    assert result["created"] == 1 and result["updated"] == 1, result


def test_an_entrys_check_type_is_matched_exactly():
    """`synthetic_entries` matches the raw check_type: the schema must not
    accept a variant the raw match misses."""
    for variant in (" synthetic", "Synthetic", "SYNTHETIC", "synthetic "):
        with pytest.raises(ValidationError):
            CheckExport.model_validate(_synthetic("x", check_type=variant))
