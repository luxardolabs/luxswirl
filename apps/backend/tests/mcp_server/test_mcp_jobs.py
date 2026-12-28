"""Agent jobs over MCP: a list is short, a scan lists each host once, its counts agree
with that listing, and its open ports become checks."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from app.mcp.tools.jobs import TOOLS
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.services.core.network_scan_core_service import NetworkScanCoreService
from fixtures.factories import make_agent
from fixtures.mcp_client import make_mcp_token, mcp_client
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SCHEMAS: dict[str, dict[str, Any]] = {t.name: t.inputSchema for t in TOOLS}

# A hypervisor (web, SSH and 8009), an MQTT broker, and a host with nothing open.
HOSTS = [
    {"ip": "10.1.0.5", "hostname": "pve.lan", "open_ports": [22, 443, 8009]},
    {"ip": "10.1.0.6", "hostname": None, "open_ports": [1883]},
    {"ip": "10.1.0.7", "hostname": None, "open_ports": []},
]
PORTS = [22, 443, 1883, 8009]


async def _token(db: AsyncSession, role: str = "editor") -> str:
    return (await make_mcp_token(db, role, ["*"]))[1]


async def _scan(db: AsyncSession, **fields: Any) -> tuple[UUID, UUID]:
    """A finished scan as the server stores one: (job id, agent id)."""
    agent = make_agent(hostname="probe-1")
    db.add(agent)
    await db.flush()
    result = {
        "subnet": "10.1.0.0/24",
        "hosts_scanned": 254,
        "hosts_responding": len(HOSTS),
        "scan_duration_seconds": 12.5,
        "discovered_hosts": HOSTS,
        "scan_params": {"ports": PORTS, "timeout": 10, "max_concurrent": 100},
    }
    values: dict[str, Any] = {
        "job_type": JobType.NETWORK_SCAN,
        "agent_id": agent.id,
        "params": {"subnet": "10.1.0.0/24", "ports": PORTS},
        "status": JobStatus.COMPLETED,
        "result": NetworkScanCoreService.enrich_result(result),
        **fields,
    }
    job = Job(**values)
    db.add(job)
    await db.flush()
    return job.id, agent.id


async def test_a_list_carries_each_jobs_figures_and_not_its_result(
    db: AsyncSession,
) -> None:
    job_id, agent_id = await _scan(db, tags=["lan"])
    async with mcp_client(await _token(db, "viewer")) as mcp:
        page = await mcp.call("list_jobs")

    assert page["total"] == 1
    (job,) = page["items"]
    assert (job["id"], job["agent_id"], job["agent_hostname"]) == (
        str(job_id),
        str(agent_id),
        "probe-1",
    )
    assert (job["job_type"], job["status"], job["tags"]) == (
        "network_scan",
        "completed",
        ["lan"],
    )
    assert job["params"]["subnet"] == "10.1.0.0/24"
    assert job["duration_seconds"] == 12.5
    assert job["result"] is None
    assert job["result_summary"] == {
        "hosts_scanned": 254,
        "hosts_found": 3,
        "hosts_not_tried": 0,
        "hosts_with_ports_not_tried": 0,
        "web": 1,
        "ssh": 1,
        "database": 0,
        "other": 2,
        "no_open_ports": 1,
        "services": {"MQTT": 1},
    }
    assert "10.1.0.6" not in json.dumps(page)


async def test_a_scan_that_ran_out_of_time_says_what_it_did_not_try(
    db: AsyncSession,
) -> None:
    cut = {**HOSTS[0], "ports_not_tried": "22, 8000-8100"}
    odd = {**HOSTS[1], "ports_not_tried": "<b>all</b>"}
    result = {"discovered_hosts": [cut, odd], "hosts_not_tried": 4}
    job_id, _ = await _scan(db, result=result)
    async with mcp_client(await _token(db)) as mcp:
        job = await mcp.call("get_job", {"job_id": str(job_id)})
        page = await mcp.call("list_jobs")

    for figures in (job["result"], page["items"][0]["result_summary"]):
        assert figures["hosts_not_tried"] == 4
        assert figures["hosts_with_ports_not_tried"] == 1
    assert [h["ports_not_tried"] for h in job["result"]["discovered_hosts"]] == [
        "22, 8000-8100",
        None,
    ]


async def test_a_list_returns_the_results_when_they_are_asked_for(
    db: AsyncSession,
) -> None:
    await _scan(db)
    async with mcp_client(await _token(db)) as mcp:
        page = await mcp.call("list_jobs", {"include_result": True})
        refused = await mcp.refused("list_jobs", {"include_result": "yes"})

    assert [h["ip"] for h in page["items"][0]["result"]["discovered_hosts"]] == [
        h["ip"] for h in HOSTS
    ]
    assert "include_result must be true or false" in refused


async def test_a_list_keeps_only_the_jobs_with_a_tag(db: AsyncSession) -> None:
    await _scan(db, tags=None)
    await _scan(db, tags=["office"])
    wanted, _ = await _scan(db, tags=["lan", "nightly"])
    async with mcp_client(await _token(db)) as mcp:
        page = await mcp.call("list_jobs", {"tag": "nightly"})
        part_of_one = await mcp.call("list_jobs", {"tag": "night"})
        too_long = await mcp.refused("list_jobs", {"tag": "x" * 101})

    assert [job["id"] for job in page["items"]] == [str(wanted)]
    assert part_of_one["total"] == 0
    assert "at most 100 characters" in too_long


async def test_a_scan_lists_each_host_once_with_counts_that_agree(
    db: AsyncSession,
) -> None:
    job_id, _ = await _scan(db)
    async with mcp_client(await _token(db)) as mcp:
        job = await mcp.call("get_job", {"job_id": str(job_id)})

    result = job["result"]
    assert json.dumps(job).count('"10.1.0.5"') == 1
    assert [h["categories"] for h in result["discovered_hosts"]] == [
        ["ssh", "web", "other"],
        ["other"],
        [],
    ]
    listed = [c for h in result["discovered_hosts"] for c in h["categories"]]
    assert result["category_counts"] == {
        "web": listed.count("web"),
        "ssh": listed.count("ssh"),
        "database": 0,
        "other": listed.count("other"),
        "no_open_ports": 1,
    }
    assert result["hosts_scanned"] == 254


async def _targets(db: AsyncSession, agent_id: UUID) -> list[tuple[str, str, str]]:
    db.expire_all()
    checks = await db.scalars(select(Check).where(Check.agent_id == agent_id))
    return sorted((c.display_name, c.check_type, c.target) for c in checks)


async def test_the_ports_no_other_kind_covers_become_tcp_checks(
    db: AsyncSession,
) -> None:
    job_id, agent_id = await _scan(db)
    call = {
        "job_id": str(job_id),
        "checks": {"kind": "tcp", "agent_id": str(agent_id)},
    }
    async with mcp_client(await _token(db)) as mcp:
        made = await mcp.call("create_checks_from_job", call)
        again = await mcp.call("create_checks_from_job", call)

    none_refused = {"refused": 0, "errors": []}
    assert made == {"created": 2, "skipped": 0, **none_refused}
    assert again == {"created": 0, "skipped": 2, **none_refused}
    assert await _targets(db, agent_id) == [
        ("tcp_10_1_0_6_1883", "tcp", "10.1.0.6:1883"),
        ("tcp_pve_lan_8009", "tcp", "pve.lan:8009"),
    ]


def test_a_client_can_hold_its_arguments_to_the_schema() -> None:
    schema = SCHEMAS["create_checks_from_job"]
    body = {"kind": "tcp", "agent_id": "7c1f3f0e-9f0c-4d43-8d1a-0a1c1f2b3c4d"}

    Draft202012Validator(schema).validate({"job_id": "x", "checks": body})
    wrong = Draft202012Validator(schema).iter_errors(
        {"job_id": "x", "checks": {**body, "kind": "no-such-kind"}}
    )
    assert any("no-such-kind" in error.message for error in wrong)


@pytest.mark.parametrize("tool", sorted(SCHEMAS))
def test_a_tools_references_point_inside_its_own_schema(tool: str) -> None:
    schema = SCHEMAS[tool]

    def references(node: Any) -> list[str]:
        if isinstance(node, dict):
            own = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
            return own + [r for value in node.values() for r in references(value)]
        if isinstance(node, list):
            return [r for value in node for r in references(value)]
        return []

    for reference in references(schema):
        name = reference.removeprefix("#/$defs/")
        assert name in schema.get("$defs", {}), f"{tool}: {reference}"
