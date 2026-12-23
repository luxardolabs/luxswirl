"""A job list answers whatever an agent's job result holds."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.job_model import Job
from fixtures.factories import make_agent
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOST = {"ip": "192.0.2.5", "hostname": None, "open_ports": [80, 9999]}
RESULTS: dict[str, tuple[str, Any]] = {
    "control": ("network_scan", {"discovered_hosts": [HOST]}),
    "hosts text": ("network_scan", {"discovered_hosts": "x"}),
    "hosts of nulls": ("network_scan", {"discovered_hosts": [None, 5, "x"]}),
    "ports text": (
        "network_scan",
        {"discovered_hosts": [{**HOST, "open_ports": "80"}]},
    ),
    "ports nested": (
        "network_scan",
        {"discovered_hosts": [{**HOST, "open_ports": [[1], {}, True, None, "80"]}]},
    ),
    "categories text": (
        "network_scan",
        {"discovered_hosts": [HOST], "categorized_hosts": "x", "summary": 5},
    ),
    "figures as text": (
        "network_scan",
        {"discovered_hosts": [HOST], "hosts_scanned": {"a": 1}, "chunk_metrics": 5},
    ),
    "discover odd": ("network_discover", {"interfaces": 5, "suggested_scan": {"a": 1}}),
    "discover list": ("network_discover", {"interfaces": [None]}),
}


@pytest.mark.parametrize("case", RESULTS)
async def test_the_list_answers_whatever_a_result_holds(
    db: AsyncSession, case: str
) -> None:
    job_type, result = RESULTS[case]
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        agent_id=agent.id,
        job_type=job_type,
        status="completed",
        params={},
        result=result,
    )
    db.add(job)
    await db.flush()
    _, token = await user_with_token(db, "editor", ["*:*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        for include in (False, True):
            page = await mcp.ok("list_jobs", include_result=include)
            assert page["items"]
        await mcp.ok("get_job", job_id=str(job.id))
        if job_type == "network_scan":
            for kind in ("ping", "web", "tcp"):
                _, text = await mcp.call(
                    "create_checks_from_job",
                    job_id=str(job.id),
                    checks={"kind": kind, "agent_id": str(agent.id)},
                )
                assert "the tool failed" not in text, kind
