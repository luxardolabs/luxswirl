"""Checks made from a scan by template: which host and port gets which check, the host's
ping check as parent, names from reverse DNS, and a dry run that agrees and leaves
nothing."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOSTS = [
    {"ip": "10.0.0.10", "hostname": "nas.example.com", "open_ports": [22, 443, 8006]},
    {"ip": "10.0.0.11", "hostname": None, "open_ports": [5432, 9100]},
]
RULES = [
    {"category": "host", "tags": ["ping"]},
    {"ports": [8006], "check_type": "http", "tags": ["proxmox"], "verify_ssl": False},
    {"category": "web", "expected_status": 204, "interval_seconds": 300},
    {"category": "ssh"},
    {"category": "database"},
]


async def _scan(
    db: AsyncSession, hosts: list[dict[str, Any]] | None = None, **fields: Any
) -> tuple[UUID, UUID]:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        **{
            "job_type": JobType.NETWORK_SCAN,
            "agent_id": agent.id,
            "status": JobStatus.COMPLETED,
            "params": {},
            "result": {"discovered_hosts": hosts or HOSTS},
            **fields,
        }
    )
    db.add(job)
    await db.flush()
    return job.id, agent.id


async def _make(
    db: AsyncSession,
    job_id: UUID,
    agent_id: UUID,
    *,
    refused: bool = False,
    **body: Any,
) -> Any:
    _, token = await make_mcp_token(db, "editor", ["jobs:write", "checks:write"])
    call = {"job_id": str(job_id), "checks": {"agent_id": str(agent_id), **body}}
    async with mcp_client(token) as mcp:
        ask = mcp.refused if refused else mcp.call
        return await ask("create_checks_from_job", call)


async def _checks(db: AsyncSession, agent_id: UUID) -> dict[str, Check]:
    db.expire_all()
    rows = await db.scalars(select(Check).where(Check.agent_id == agent_id))
    return {check.display_name: check for check in rows}


async def test_a_template_makes_each_check_under_its_hosts_ping(
    db: AsyncSession,
) -> None:
    job, agent = await _scan(db)
    template = {"rules": RULES}
    told = await _make(db, job, agent, template=template, tags=["store"], dry_run=True)
    assert told["dry_run"] is True
    assert await _checks(db, agent) == {}

    made = await _make(db, job, agent, template=template, tags=["store"])
    assert {**told, "dry_run": None} == {**made, "dry_run": None}
    checks = await _checks(db, agent)
    assert {name: (c.check_type, c.target) for name, c in checks.items()} == {
        "ping_nas_example_com": ("ping", "nas.example.com"),
        "ssh_nas_example_com_22": ("tcp", "nas.example.com:22"),
        "http_nas_example_com_443": ("http", "https://nas.example.com:443"),
        "http_nas_example_com_8006": (
            "http",
            checks["http_nas_example_com_8006"].target,
        ),
        "ping_10_0_0_11": ("ping", "10.0.0.11"),
        "db_10_0_0_11_5432": ("tcp", "10.0.0.11:5432"),
    }
    ping = checks["ping_nas_example_com"]
    web = checks["http_nas_example_com_443"]
    assert (web.depends_on_check_id, web.expected_status) == (ping.id, 204)
    assert (web.interval_seconds, web.tags) == (300, ["store"])
    assert checks["http_nas_example_com_8006"].tags == ["store", "proxmox"]
    assert checks["http_nas_example_com_8006"].verify_ssl is False
    assert ping.depends_on_check_id is None
    assert (made["created"], made["skipped"], made["refused"]) == (6, 0, 0)
    by_name = {check["name"]: check for check in made["checks"]}
    assert by_name["http_nas_example_com_443"]["depends_on"] == "ping_nas_example_com"

    again = await _make(db, job, agent, template=template)
    assert (again["created"], again["skipped"], again["checks"]) == (0, 6, [])


async def test_a_check_the_agent_has_under_another_name_is_kept_and_used(
    db: AsyncSession,
) -> None:
    job, agent = await _scan(db, HOSTS[:1])
    mine = make_check(
        agent_id=agent, display_name="NAS", check_type="ping", target="10.0.0.10"
    )
    ssh = make_check(
        agent_id=agent,
        display_name="shell",
        check_type="tcp",
        target="nas.example.com:22",
    )
    db.add_all([mine, ssh])
    await db.flush()
    mine_id = mine.id

    made = await _make(
        db,
        job,
        agent,
        template={
            "rules": [{"category": "host"}, {"category": "ssh"}, {"category": "web"}]
        },
    )
    assert [(c["name"], c["depends_on"]) for c in made["checks"]] == [
        ("http_nas_example_com_443", "NAS")
    ]
    assert made["skipped"] == 2
    checks = await _checks(db, agent)
    assert checks["http_nas_example_com_443"].depends_on_check_id == mine_id


async def test_a_name_hosts_share_is_not_used_and_neither_is_any_by_address(
    db: AsyncSession,
) -> None:
    pool = [
        {"ip": f"10.0.1.{n}", "hostname": "pool.example.com", "open_ports": []}
        for n in (1, 2)
    ]
    job, agent = await _scan(db, [*pool, HOSTS[0]])
    hosts = {"rules": [{"category": "host"}]}
    made = await _make(db, job, agent, template=hosts, dry_run=True)
    assert {c["target"] for c in made["checks"]} == {
        "10.0.1.1",
        "10.0.1.2",
        "nas.example.com",
    }
    template = {**hosts, "named_by": "address", "hosts": ["10.0.0.10"]}
    made = await _make(db, job, agent, template=template, dry_run=True)
    assert [c["name"] for c in made["checks"]] == ["ping_10_0_0_10"]


async def test_no_parent_when_none_is_asked_for_or_there_is_no_ping(
    db: AsyncSession,
) -> None:
    job, agent = await _scan(db, HOSTS[:1])
    for template in (
        {"rules": [{"category": "ssh"}]},
        {"rules": [{"category": "host"}, {"category": "ssh"}], "under_ping": False},
    ):
        made = await _make(db, job, agent, template=template, dry_run=True)
        assert {c["depends_on"] for c in made["checks"]} == {None}


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ({}, "kind or a template"),
        ({"kind": "ping", "template": {"rules": [{"category": "host"}]}}, "one of"),
        ({"template": {"rules": []}}, "rules"),
        ({"template": {"rules": [{"tags": ["x"]}]}}, "category or ports"),
        ({"template": {"rules": [{"category": "ssh", "check_type": "ping"}]}}, "ping"),
        ({"template": {"rules": [{"category": "host", "check_type": "tcp"}]}}, "ping"),
        ({"template": {"rules": [{"category": "ssh", "verify_ssl": True}]}}, "http"),
        (
            {"template": {"rules": [{"category": "host"}], "hosts": ["10.9.9.9"]}},
            "10.9.9.9",
        ),
    ],
)
async def test_a_body_that_says_too_little_or_too_much_is_refused(
    db: AsyncSession, body: dict[str, Any], said: str
) -> None:
    job, agent = await _scan(db)
    assert said in await _make(db, job, agent, refused=True, **body)
    assert await _checks(db, agent) == {}


async def test_a_dry_run_of_one_kind_agrees_with_the_real_one(db: AsyncSession) -> None:
    job, agent = await _scan(db)
    told = await _make(db, job, agent, kind="ssh", dry_run=True)
    assert await _checks(db, agent) == {}
    made = await _make(db, job, agent, kind="ssh")
    assert made == {"created": 1, "skipped": 0, "refused": 0, "errors": []}
    assert {key: told[key] for key in made} == made
    assert [c["name"] for c in told["checks"]] == list(await _checks(db, agent))


async def test_only_a_completed_scan_and_an_agent_that_takes_checks(
    db: AsyncSession,
) -> None:
    template = {"rules": [{"category": "host"}]}
    job, agent = await _scan(db, status=JobStatus.RUNNING)
    said = await _make(db, job, agent, refused=True, template=template)
    assert "completed network scan" in said

    job, _ = await _scan(db)
    archived = make_agent(approval_status="archived")
    db.add(archived)
    await db.flush()
    said = await _make(
        db, job, archived.id, refused=True, template=template, dry_run=True
    )
    assert "takes no checks" in said
