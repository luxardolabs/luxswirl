"""A host's reverse name is whatever the owner of its address says: an address is never
taken as one, and a public address's name never stands for the host."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.job_result import scan_hosts
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "10.0.0.7",
        "10.7",
        "167772167",
        "0x0a000007",
        "0xA.0.0.7",
        "012.0.0.7",
        "0x",
        "nas.7",
        "a.0x7f",
        "localhost",
        "LocalHost.localdomain",
        "localhost.example.com",
        "db.localhost",
        "localhost4",
        "localhost6",
        "localhost6.localdomain6",
        "ip6-localhost",
        "IP6-Loopback.example.com",
        "ip6-allnodes",
        "loopback",
        "host.docker.internal",
    ],
)
def test_no_form_of_an_address_is_a_name(name: str) -> None:
    (host,) = scan_hosts([{"ip": "10.0.0.5", "hostname": name}])
    assert host["hostname"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "7.example.com",
        "nas7",
        "0xbeef.lan",
        "10-0-0-7.lan",
        "WIN_PC",
        "a.b",
        "nas.localdomain",
        "ip6-gw.lan",
    ],
)
def test_a_name_with_figures_in_it_stays_one(name: str) -> None:
    (host,) = scan_hosts([{"ip": "10.0.0.5", "hostname": name}])
    assert host["hostname"] == name


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _check(
    db: AsyncSession, agent_id: UUID, name: str, kind: str, target: str
) -> None:
    db.add(
        make_check(agent_id=agent_id, display_name=name, check_type=kind, target=target)
    )
    await db.flush()


async def _scan(db: AsyncSession, agent_id: UUID, *hosts: dict[str, Any]) -> str:
    job = Job(
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent_id,
        status=JobStatus.COMPLETED,
        params={},
        result={"discovered_hosts": list(hosts)},
    )
    db.add(job)
    await db.flush()
    return str(job.id)


async def _call(db: AsyncSession, tool: str, arguments: dict[str, Any]) -> Any:
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


def _host(ip: str, name: str | None, *ports: int) -> dict[str, Any]:
    return {"ip": ip, "hostname": name, "open_ports": list(ports)}


@pytest.mark.integration
async def test_a_machine_named_as_anothers_address_is_not_the_other(
    db: AsyncSession,
) -> None:
    agent = await _agent(db)
    await _check(db, agent, "ping5", "ping", "10.0.0.5")
    await _check(db, agent, "ssh7", "tcp", "10.0.0.7:22")
    job = await _scan(
        db, agent, _host("10.0.0.5", "10.0.0.7", 22), _host("10.0.0.7", None, 22)
    )

    assert (await _call(db, "suggest_check_parents", {}))["suggestions"] == []
    told = await _call(db, "get_scan_coverage", {"job_id": job})
    assert {h["ip"]: h["watched_ports"] for h in told["hosts"]} == {"10.0.0.5": []}


@pytest.mark.integration
@pytest.mark.parametrize("way", ["kind", "template"])
async def test_each_machine_gets_a_check_of_its_own(db: AsyncSession, way: str) -> None:
    agent = await _agent(db)
    job = await _scan(
        db, agent, _host("10.0.0.5", "10.0.0.7", 22), _host("10.0.0.7", None, 22)
    )
    how: dict[str, Any] = (
        {"kind": "ssh"}
        if way == "kind"
        else {"template": {"rules": [{"category": "ssh"}]}}
    )
    await _call(
        db,
        "create_checks_from_job",
        {"job_id": job, "checks": {"agent_id": str(agent), **how}},
    )
    db.expire_all()
    targets = await db.scalars(select(Check.target).where(Check.agent_id == agent))
    assert set(targets) == {"10.0.0.5:22", "10.0.0.7:22"}


@pytest.mark.integration
async def test_the_name_of_a_public_address_is_its_owners_word(
    db: AsyncSession,
) -> None:
    """A stranger's address that calls itself by a site the agent watches: the site's
    check does not watch it, is not put under its ping, and is no target of ours."""
    agent = await _agent(db)
    await _check(db, agent, "site", "http", "https://www.example.com")
    await _check(db, agent, "stranger", "ping", "8.8.8.8")
    job = await _scan(db, agent, _host("8.8.8.8", "www.example.com", 443))

    assert (await _call(db, "suggest_check_parents", {}))["suggestions"] == []
    (gap,) = (await _call(db, "get_scan_coverage", {"job_id": job}))["hosts"]
    (port,) = gap["unwatched_ports"]
    assert [(n["name"], n["why"]) for n in port["near"]] == [("site", "name")]

    made = await _call(
        db,
        "create_checks_from_job",
        {
            "job_id": job,
            "checks": {
                "agent_id": str(agent),
                "template": {"rules": [{"category": "web"}]},
                "dry_run": True,
            },
        },
    )
    assert [(c["target"], c["depends_on"]) for c in made["checks"]] == [
        ("https://8.8.8.8:443", "stranger")
    ]
