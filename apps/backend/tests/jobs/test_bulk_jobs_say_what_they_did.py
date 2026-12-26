"""What a caller of the bulk tools is told: a job that changed nothing failed, an
import counts its entries, one it cannot take is refused when it is sent, and a URL
with a port and no scheme makes an http check."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import func, select, update


async def _token(maker, role: str = "admin") -> str:
    async with maker() as s:
        _, token = await make_mcp_token(s, role, ["*"])
        await s.commit()
    return token


async def _agent(maker) -> UUID:
    async with maker() as s:
        agent = make_agent()
        s.add(agent)
        await s.commit()
        return agent.id


async def _call(token: str, tool: str, arguments: dict[str, Any]) -> Any:
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


async def _ran(maker, job: dict[str, Any]) -> MaintenanceJob:
    register_all()
    assert await process_next_job()
    async with maker() as s:
        row = await s.get(MaintenanceJob, UUID(job["id"]))
        assert row is not None
        return row


@pytest.mark.integration
async def test_a_bulk_update_that_changed_nothing_failed(worker_db) -> None:
    agent_id, target_id = await _agent(worker_db), await _agent(worker_db)
    async with worker_db() as s:
        checks = [make_check(agent_id=agent_id) for _ in range(2)]
        s.add_all(checks)
        await s.commit()
        ids = [str(check.id) for check in checks]
    job = await _call(
        await _token(worker_db, "editor"),
        "bulk_update_checks",
        {"check_ids": ids, "agent_id": str(target_id)},
    )
    async with worker_db() as s:
        model = type(make_agent())
        await s.execute(
            update(model)
            .where(model.id == target_id)
            .values(approval_status="archived")
        )
        await s.commit()
    row = await _ran(worker_db, job)
    assert (row.progress or {})["failure_count"] == 2
    assert row.status == "failed"
    assert "takes no checks" in (row.error or "")


@pytest.mark.integration
async def test_an_imports_total_is_its_entries(worker_db) -> None:
    """The entry is made and its parent refused: one entry, made, and no failure."""
    entry = {
        "name": "c",
        "check_type": "ping",
        "target": "127.0.0.1",
        "depends_on": "none",
    }
    job = await _call(
        await _token(worker_db),
        "import_checks",
        {"agent_id": str(await _agent(worker_db)), "checks": [entry]},
    )
    progress = (await _ran(worker_db, job)).progress or {}
    assert (progress["created"], progress["failure_count"]) == (1, 0)
    assert (progress["total"], progress["errors"]) == (1, [])
    assert progress["parent_not_linked_count"] == 1
    (told,) = progress["parent_not_linked"]
    assert told.startswith("c: ") and told.endswith("it depends on nothing")
    assert progress["message"] == (
        "Imported 1 check(s): 1 created, 0 updated; 1 not linked to the parent named"
    )


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["merge", "replace"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("interval", 0),
        ("timeout", 301),
        ("retry_attempts", 11),
        ("retry_interval_seconds", 0),
        ("port", 70000),
        ("query", "q" * 5001),
    ],
)
async def test_an_entry_out_of_bounds_refuses_the_import(
    worker_db, mode: str, field: str, value: object
) -> None:
    good = {"name": "good", "check_type": "ping", "target": "127.0.0.1"}
    bad = {**good, "name": "odd one", field: value}
    arguments = {
        "agent_id": str(await _agent(worker_db)),
        "mode": mode,
        "checks": [good, bad],
    }
    async with mcp_client(await _token(worker_db)) as mcp:
        said = await mcp.refused("import_checks", arguments)
    assert "Entry 2" in said and "odd one" in said and field in said, said
    async with worker_db() as s:
        assert await s.scalar(select(func.count()).select_from(MaintenanceJob)) == 0


@pytest.mark.integration
async def test_a_host_and_port_with_no_scheme_makes_an_http_check(worker_db) -> None:
    agent_id = await _agent(worker_db)
    job = await _call(
        await _token(worker_db),
        "bulk_create_checks",
        {"agent_id": str(agent_id), "items": [{"url": "example.test:8080/health"}]},
    )
    row = await _ran(worker_db, job)
    async with worker_db() as s:
        made = [
            (check.check_type, check.target)
            for check in await s.scalars(
                select(Check).where(Check.agent_id == agent_id)
            )
        ]
    assert made == [("http", "https://example.test:8080/health")], row.progress


@pytest.mark.parametrize(
    "url",
    ["example.test:8080", "example.test:8080/health?a=b", "localhost:3000/", "db:80#x"],
)
def test_a_host_port_and_path_read_as_https(url: str) -> None:
    check_type, full_url, parsed = CheckCoreService.classify_bulk_url(url)
    assert (check_type, full_url) == ("http", f"https://{url}")
    assert parsed.hostname == url.split(":")[0]


@pytest.mark.parametrize(
    "url",
    [
        "user:pw@db.example.test",
        "user:8080@db.example.test/x",
        "user:8080/pw@db.example.test",
        "example.test:0/x",
        "example.test:65536/x",
        "example.test:80a/x",
        "javascript:alert(1)",
        "ftp://example.test:21/x",
    ],
)
def test_what_may_be_a_user_and_password_does_not(url: str) -> None:
    with pytest.raises(ValueError, match="no check type"):
        CheckCoreService.classify_bulk_url(url)
