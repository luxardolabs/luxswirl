"""What a completed scan found that no check watches: matched by address and by the name
the scan gave, for the checks that run on the scan's own agent."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.check_reach import HostNames, LikeNames, one_host, reach_of
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType, UserRole
from app.models.job_model import Job
from app.services.core.scan_coverage_core_service import ScanCoverageCoreService
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy.ext.asyncio import AsyncSession

HOSTS = [
    {"ip": "10.0.0.10", "hostname": "nas.example.com", "open_ports": [22, 443]},
    {"ip": "10.0.0.11", "hostname": None, "open_ports": [5432]},
    {"ip": "10.0.0.12", "hostname": None, "open_ports": []},
]


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _scan(
    db: AsyncSession,
    agent_id: UUID,
    hosts: object = None,
    **fields: Any,
) -> UUID:
    job = Job(
        **{
            "job_type": JobType.NETWORK_SCAN,
            "agent_id": agent_id,
            "status": JobStatus.COMPLETED,
            "params": {},
            "result": {"discovered_hosts": HOSTS if hosts is None else hosts},
            **fields,
        }
    )
    db.add(job)
    await db.flush()
    return job.id


async def _check(
    db: AsyncSession,
    agent_id: UUID,
    name: str,
    check_type: str,
    target: str,
    **more: Any,
) -> UUID:
    check = make_check(
        agent_id=agent_id,
        display_name=name,
        check_type=check_type,
        target=target,
        **more,
    )
    db.add(check)
    await db.flush()
    return check.id


async def _coverage(
    db: AsyncSession, job_id: UUID, role: str = "viewer", **more: Any
) -> dict[str, Any]:
    _, token = await make_mcp_token(db, role, ["jobs:read", "checks:read"])
    async with mcp_client(token) as mcp:
        told: dict[str, Any] = await mcp.call(
            "get_scan_coverage", {"job_id": str(job_id), **more}
        )
    return told


def _gaps(told: dict[str, Any]) -> dict[str, list[int]]:
    return {h["ip"]: [p["port"] for p in h["unwatched_ports"]] for h in told["hosts"]}


@pytest.mark.integration
async def test_a_port_is_watched_by_address_or_by_the_name_the_scan_gave(
    db: AsyncSession,
) -> None:
    agent = await _agent(db)
    job = await _scan(db, agent)
    assert _gaps(await _coverage(db, job)) == {
        "10.0.0.10": [22, 443],
        "10.0.0.11": [5432],
        "10.0.0.12": [],
    }

    await _check(db, agent, "web", "http", "https://NAS.example.com./health")
    await _check(db, agent, "ssh", "tcp", "10.0.0.10:22")
    await _check(
        db,
        agent,
        "sql",
        "postgres",
        "db",
        check_config={"connection_string": "postgresql://u:p@10.0.0.11/app"},
    )
    await _check(db, agent, "up", "ping", "10.0.0.12")

    told = await _coverage(db, job)
    assert told["hosts"] == []
    assert (told["hosts_found"], told["hosts_unwatched"]) == (3, 0)
    assert (told["ports_found"], told["ports_unwatched"]) == (3, 0)


@pytest.mark.integration
async def test_what_does_not_count_is_named_beside_the_gap(db: AsyncSession) -> None:
    """A disabled check, another site's check of the same private address, and a short
    name that may be the host's."""
    agent, other_site = await _agent(db), await _agent(db)
    job = await _scan(db, agent)
    await _check(db, agent, "off", "tcp", "10.0.0.10:22", enabled=False)
    await _check(db, other_site, "theirs", "tcp", "10.0.0.11:5432")
    await _check(db, agent, "short", "http", "https://nas")

    told = await _coverage(db, job)
    near = {
        (host["ip"], port["port"]): [(n["name"], n["why"]) for n in port["near"]]
        for host in told["hosts"]
        for port in host["unwatched_ports"]
    }
    assert near == {
        ("10.0.0.10", 22): [("off", "disabled")],
        ("10.0.0.10", 443): [("short", "name")],
        ("10.0.0.11", 5432): [("theirs", "other_agent")],
    }
    assert told["hosts_unwatched"] == 3
    assert "looked up" in told["compared"]


@pytest.mark.integration
async def test_a_name_several_addresses_share_watches_none_of_them(
    db: AsyncSession,
) -> None:
    agent = await _agent(db)
    pool = [
        {"ip": f"10.0.1.{n}", "hostname": "pool.example.com", "open_ports": [80]}
        for n in (1, 2)
    ]
    job = await _scan(db, agent, pool)
    await _check(db, agent, "pool", "http", "http://pool.example.com")

    told = await _coverage(db, job)
    assert _gaps(told) == {"10.0.1.1": [80], "10.0.1.2": [80]}
    assert [h["unwatched_ports"][0]["near"][0]["why"] for h in told["hosts"]] == [
        "name",
        "name",
    ]


@pytest.mark.integration
async def test_a_replicated_check_that_runs_here_counts(db: AsyncSession) -> None:
    agent, owner = await _agent(db), await _agent(db)
    job = await _scan(db, agent, HOSTS[1:2])
    row = await db.get(type(make_agent()), agent)
    assert row is not None
    await _check(
        db,
        owner,
        "sql",
        "tcp",
        "10.0.0.11:5432",
        assignment_mode="replicate",
        agent_selector={"agent_ids": [row.agent_name]},
    )
    assert (await _coverage(db, job))["hosts"] == []


@pytest.mark.integration
async def test_the_limit_leaves_out_and_counts(db: AsyncSession) -> None:
    job = await _scan(db, await _agent(db))
    told = await _coverage(db, job, limit=1)
    assert ([h["ip"] for h in told["hosts"]], told["hosts_not_listed"]) == (
        ["10.0.0.10"],
        2,
    )
    assert told["hosts_unwatched"] == 3


@pytest.mark.integration
async def test_an_odd_result_is_read_for_what_it_holds(db: AsyncSession) -> None:
    job = await _scan(
        db,
        await _agent(db),
        [
            "no host",
            {"ip": "10.0.0.9", "hostname": "a@b", "open_ports": ["22", 80, 80, True]},
            {"ip": None, "hostname": None, "open_ports": [1]},
        ],
    )
    assert _gaps(await _coverage(db, job)) == {"10.0.0.9": [80]}


@pytest.mark.integration
@pytest.mark.parametrize(
    "fields",
    [
        {"status": JobStatus.RUNNING},
        {"job_type": JobType.NETWORK_DISCOVER},
        {"result": None},
    ],
)
async def test_only_a_completed_scan_has_a_coverage(
    db: AsyncSession, fields: dict[str, Any]
) -> None:
    job = await _scan(db, await _agent(db), **fields)
    _, token = await make_mcp_token(db, "viewer", ["jobs:read", "checks:read"])
    async with mcp_client(token) as mcp:
        assert "completed network scan" in await mcp.refused(
            "get_scan_coverage", {"job_id": str(job)}
        )
        assert "not found" in (
            await mcp.refused("get_scan_coverage", {"job_id": str(uuid4())})
        )


@pytest.mark.integration
async def test_it_reads_checks_so_the_token_must(db: AsyncSession) -> None:
    job = await _scan(db, await _agent(db))
    _, token = await make_mcp_token(db, "viewer", ["jobs:read"])
    async with mcp_client(token) as mcp:
        assert "checks:read" in await mcp.refused(
            "get_scan_coverage", {"job_id": str(job)}
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "host"),
    [
        ("NAS.Lan.", "nas.lan"),
        ("[2001:DB8::1]", "2001:db8::1"),
        ("::ffff:10.0.0.1", "10.0.0.1"),
        ("fe80::1%eth0", "fe80::1"),
        ("***", None),
        ("a,b", None),
        ("", None),
        (None, None),
    ],
)
def test_one_spelling_of_a_host(text: str | None, host: str | None) -> None:
    assert one_host(text) == host


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fields", "reach"),
    [
        ({"check_type": "ping", "target": "10.0.0.1"}, ("10.0.0.1", None)),
        ({"check_type": "http", "target": "http://a.example/x"}, ("a.example", 80)),
        ({"check_type": "http", "target": "https://u:p@a.example"}, ("a.example", 443)),
        (
            {
                "check_type": "http",
                "target": "https://a.example",
                "check_config": {"connect_to": "10.0.0.2:8443"},
            },
            ("10.0.0.2", 8443),
        ),
        ({"check_type": "tcp", "target": "[::1]:22"}, ("::1", 22)),
        (
            {
                "check_type": "dns",
                "target": "example.com",
                "check_config": {"nameserver": "10.0.0.3"},
            },
            ("10.0.0.3", 53),
        ),
        ({"check_type": "dns", "target": "example.com"}, None),
        (
            {
                "check_type": "mysql",
                "target": "x",
                "check_config": {"connection_string": "mysql://u:p@db.lan/app"},
            },
            ("db.lan", 3306),
        ),
        (
            {
                "check_type": "postgres",
                "target": "x",
                "check_config": {"connection_string": "postgresql://u:p@a:1,b:2/app"},
            },
            None,
        ),
        ({"check_type": "heartbeat", "target": "backup"}, None),
        ({"check_type": "tcp", "target": "no port:x"}, None),
    ],
)
def test_where_a_check_connects(
    fields: dict[str, Any], reach: tuple[str, int | None] | None
) -> None:
    assert reach_of(Check(display_name="c", **fields)) == reach


@pytest.mark.unit
def test_names_that_may_be_one_machine() -> None:
    like = LikeNames(["nas.example.com", "nas", "nas.lan", "nas2", "10.0.0.1", "10"])
    assert set(like.of("nas")) == {"nas.example.com", "nas.lan"}
    assert list(like.of("nas.example.com")) == ["nas"]
    assert list(like.of("nas.example.com.au")) == ["nas", "nas.example.com"]
    assert list(like.of("nas3")) == list(like.of("na")) == []
    assert list(like.of("10.0.0.10")) == []
    names = HostNames([{"ip": "10.0.0.1", "hostname": "Nas."}])
    assert names.machine("nas") == "10.0.0.1"
    assert names.machine("other") == "other"


@pytest.mark.integration
async def test_a_gap_names_the_first_of_many_checks_near_it(db: AsyncSession) -> None:
    agent, other = await _agent(db), await _agent(db)
    job = await _scan(db, agent, [{"ip": "10.0.0.9", "open_ports": [80]}])
    db.add_all(
        make_check(
            agent_id=other,
            display_name=f"c{n:02}",
            check_type="tcp",
            target="10.0.0.9:80",
        )
        for n in range(15)
    )
    await db.flush()
    (gap,) = (await _coverage(db, job))["hosts"]
    assert [n["name"] for n in gap["near"]] == [f"c{n:02}" for n in range(10)]
    assert gap["unwatched_ports"][0]["near"] == gap["near"]


# The most addresses a scan takes, and more checks than an install has.
_SCANNED, _WATCHING = 65_536, 5_000


@pytest.mark.integration
async def test_the_largest_scan_never_holds_the_event_loop(db: AsyncSession) -> None:
    """Every host named alike to many checks, on many ports: the answer comes, and the
    loop goes on answering others meanwhile."""
    agent = await _agent(db)
    hosts = [
        {
            "ip": f"10.{n >> 16}.{n >> 8 & 255}.{n & 255}",
            "hostname": f"h{n}.a.example" if n % 2 else "h.a.example",
            "open_ports": [22, 80, 443],
        }
        for n in range(_SCANNED)
    ]
    job = await _scan(db, agent, hosts)
    db.add_all(
        make_check(
            agent_id=agent,
            display_name=f"c{n}",
            check_type="tcp",
            target=f"h{n}:22" if n % 2 else f"h.a.example.x{n}:22",
        )
        for n in range(_WATCHING)
    )
    await db.flush()
    db.expire_all()

    longest = 0.0

    async def others() -> None:
        nonlocal longest
        while True:
            start = time.perf_counter()
            await asyncio.sleep(0)
            longest = max(longest, time.perf_counter() - start)
            await asyncio.sleep(0.01)

    going_on = asyncio.create_task(others())
    start = time.perf_counter()
    told = await ScanCoverageCoreService.coverage(db, UserRole.VIEWER, job, limit=100)
    took = time.perf_counter() - start
    going_on.cancel()
    assert (told.hosts_found, len(told.hosts)) == (_SCANNED, 100)
    # Comparing each host with each check took minutes.
    assert took < 60
    assert longest < 5
