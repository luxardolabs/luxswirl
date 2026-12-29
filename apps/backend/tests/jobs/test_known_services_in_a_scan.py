"""A scan names the services it knows by their port, and makes the check that fits each:
in the panel, over the admin API and MCP. A check made from a scan before a service was
known still counts, and v1's own fields say what they said."""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from app.core.scan_panel import build_scan_view
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.services.core.network_scan_core_service import NetworkScanCoreService
from fixtures.check_runs import api
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.heartbeats import bearer
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.web_client import web_client_as
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

JOBS = "/api/v1/admin/jobs"
SERVICES = {
    53: "DNS",
    1883: "MQTT",
    8006: "Proxmox VE",
    8007: "Proxmox Backup Server",
    8086: "InfluxDB",
    8123: "Home Assistant",
    8883: "MQTT over TLS",
}
HOST = {"ip": "10.1.0.9", "hostname": "box.lan", "open_ports": sorted(SERVICES)}
WEB = {
    "http_box_lan_8006": "https://box.lan:8006",
    "http_box_lan_8007": "https://box.lan:8007",
    "http_box_lan_8086": "http://box.lan:8086/health",
    "http_box_lan_8123": "http://box.lan:8123",
}


def _result(*hosts: dict[str, Any]) -> dict[str, Any]:
    return {
        "discovered_hosts": [dict(host) for host in hosts],
        "scan_params": {"ports": sorted(SERVICES)},
    }


@pytest_asyncio.fixture
async def job(db: AsyncSession) -> Job:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    row = Job(
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent.id,
        params={
            "subnet": "10.1.0.0/24",
            "ports": sorted(SERVICES),
            "timeout": 10,
            "max_concurrent": 50,
        },
        status=JobStatus.COMPLETED,
        priority=0,
        result=_result(HOST),
    )
    db.add(row)
    await db.flush()
    return row


async def _made(db: AsyncSession, agent: Any) -> dict[str, Check]:
    rows = await db.scalars(select(Check).where(Check.agent_id == agent))
    return {check.display_name: check for check in rows}


async def _create(db: AsyncSession, job: Job, kind: str, **over: Any) -> dict[str, Any]:
    async with api() as http:
        answer = await http.post(
            f"{JOBS}/{job.id}/checks",
            headers=await bearer(db, "editor"),
            json={"kind": kind, "agent_id": str(job.agent_id), **over},
        )
    assert answer.status_code == 201, answer.text
    return dict(api_body(answer))


async def test_each_reader_names_the_services(db: AsyncSession, job: Job) -> None:
    named = [{"port": port, "name": name} for port, name in SERVICES.items()]
    _, token = await user_with_token(db, "viewer", ["*"])
    async with api() as http:
        read = await http.get(f"{JOBS}/{job.id}", headers=await bearer(db, "viewer"))
    async with mcp_http() as http:
        viewer = McpCaller(http, token)
        told = await viewer.ok("get_job", job_id=str(job.id))
        listed = await viewer.ok("list_jobs")
    async with web_client_as(db, "viewer") as web:
        panel = (await web.get(f"/jobs/{job.id}/detail")).text
    (host,) = api_body(read)["result"]["discovered_hosts"]
    (told_host,) = told["result"]["discovered_hosts"]
    assert host["services"] == told_host["services"] == named
    assert told_host["categories"] == ["other", "web"]
    (summary,) = [each["result_summary"] for each in listed["items"]]
    assert summary["services"] == dict.fromkeys(SERVICES.values(), 1)
    assert "Proxmox Backup Server" in api_body(read)["result"]["summary"]
    for name in SERVICES.values():
        assert name in panel, name


async def test_v1s_groups_are_the_same_four(job: Job) -> None:
    enriched = NetworkScanCoreService.enrich_result(job.result or {})
    assert set(enriched["hosts_by_category"]) == {
        "web_servers",
        "ssh_servers",
        "database_servers",
        "other_hosts",
    }
    assert len(enriched["hosts_by_category"]["other_hosts"]) == 1
    assert set(enriched["host_categories"]) == {
        "web_servers",
        "ssh_servers",
        "database_servers",
        "other_services",
        "no_open_ports",
    }


def test_what_an_agent_calls_a_service_is_not_read() -> None:
    forged = {"ip": "10.1.0.9", "open_ports": [22], "services": ["<b>root</b>"]}
    enriched = NetworkScanCoreService.enrich_result(_result(forged))
    (host,) = enriched["discovered_hosts"]
    (told,) = NetworkScanCoreService.one_listing(_result(forged))["discovered_hosts"]
    assert host["services"] == told["services"] == []


async def test_the_web_kind_asks_each_as_it_answers(db: AsyncSession, job: Job) -> None:
    made = await _create(db, job, "web")
    checks = await _made(db, job.agent_id)
    assert made["created"] == len(WEB)
    assert {name: check.target for name, check in checks.items()} == WEB
    assert {check.check_type for check in checks.values()} == {"http"}


async def test_the_dns_kind_asks_the_host_itself(db: AsyncSession, job: Job) -> None:
    made = await _create(db, job, "dns")
    again = await _create(db, job, "dns")
    ((name, check),) = (await _made(db, job.agent_id)).items()
    assert (made["created"], again["created"], again["skipped"]) == (1, 0, 1)
    assert name == "dns_10_1_0_9_53"
    assert (check.check_type, check.nameserver) == ("dns", "10.1.0.9")
    assert (check.target, check.record_type) == ("example.com", "A")


async def test_the_tcp_kind_still_takes_every_port_left(
    db: AsyncSession, job: Job
) -> None:
    """53 included, as v1 published it, unless the host has its DNS check."""
    await _create(db, job, "tcp")
    assert {check.target for check in (await _made(db, job.agent_id)).values()} == {
        "box.lan:53",
        "box.lan:1883",
        "box.lan:8883",
    }
    skipped = await _create(db, job, "dns")
    assert (skipped["created"], skipped["skipped"]) == (0, 1)


async def test_a_check_made_before_the_service_was_known_still_counts(
    db: AsyncSession, job: Job
) -> None:
    before = [f"tcp_box_lan_{port}" for port in SERVICES]
    db.add_all(make_check(agent_id=job.agent_id, display_name=name) for name in before)
    await db.flush()
    for kind in ("web", "dns", "tcp"):
        assert (await _create(db, job, kind))["created"] == 0, kind
    view = build_scan_view(_result(HOST), {"ping_box_lan", *before})
    assert view["scan_monitored_count"] == 1
    assert all(button["exists"] for button in view["scan_hosts"][0]["quick_checks"])
    now = {"ping_box_lan", *WEB, "dns_10_1_0_9_53", *before[1:2], *before[-1:]}
    assert build_scan_view(_result(HOST), now)["scan_monitored_count"] == 1
    assert build_scan_view(_result(HOST), now - {"dns_10_1_0_9_53"})["scan_new_count"]


async def test_named_ports_are_tcp_whatever_they_are(
    db: AsyncSession, job: Job
) -> None:
    await _create(db, job, "web")
    made = await _create(db, job, "tcp", ports=[53, 8006])
    checks = await _made(db, job.agent_id)
    assert made["created"] == 2
    assert checks["tcp_box_lan_8006"].target == "box.lan:8006"


async def _press(db: AsyncSession, job: Job, path: str, **fields: Any) -> str:
    async with web_client_as(db, "editor") as web:
        answer = await web.post(
            f"/jobs/{job.id}/{path}", data={"agent_id": str(job.agent_id), **fields}
        )
    assert answer.status_code == 200, answer.text
    return answer.text


async def test_the_panels_buttons_make_the_fitting_check(
    db: AsyncSession, job: Job
) -> None:
    await _press(db, job, "create-checks/bulk-tcp")
    made = await _made(db, job.agent_id)
    assert {name: check.check_type for name, check in made.items()} == {
        "dns_10_1_0_9_53": "dns",
        "tcp_box_lan_1883": "tcp",
        "tcp_box_lan_8883": "tcp",
    }


async def test_a_quick_button_makes_the_dns_check(db: AsyncSession, job: Job) -> None:
    (host,) = build_scan_view(_result(HOST), set())["scan_hosts"]
    button = next(each for each in host["quick_checks"] if each["port"] == 53)
    assert button["title"] == "Create DNS check for DNS (port 53)"
    await _press(db, job, "quick-create-check", **button["vals"])
    ((_, check),) = (await _made(db, job.agent_id)).items()
    assert (check.check_type, check.nameserver) == ("dns", "10.1.0.9")


def test_a_dns_server_with_no_address_gets_a_tcp_check() -> None:
    """A DNS check asks an address; a host known by its name alone has none."""
    host = {"ip": None, "hostname": "ns.lan", "open_ports": [53]}
    (shown,) = build_scan_view(_result(host), set())["scan_hosts"]
    button = shown["quick_checks"][0]
    assert button["vals"]["check_type"] == "tcp"
    assert button["vals"]["display_name"] == "tcp_ns_lan_53"


async def test_the_pool_agent_is_untouched(db: AsyncSession, job: Job) -> None:
    """Nothing here reaches another agent's checks of the same names."""
    other = make_agent(agent_name="other")
    db.add(other)
    await db.flush()
    db.add(make_check(agent_id=other.id, display_name="tcp_box_lan_8006"))
    await db.flush()
    assert (await _create(db, job, "web"))["created"] == len(WEB)
    assert isinstance(other, Agent)


async def test_the_other_ports_button_makes_all_or_none(
    db: AsyncSession, job: Job
) -> None:
    many = {"ip": "10.1.0.54", "open_ports": list(range(30000, 40001))}
    job.result = _result({"ip": "10.1.0.53", "open_ports": [53]}, many)
    await db.flush()
    async with web_client_as(db, "editor") as web:
        answer = await web.post(
            f"/jobs/{job.id}/create-checks/bulk-tcp",
            data={"agent_id": str(job.agent_id)},
        )
    assert "at most 10,000 checks" in answer.text
    assert await _made(db, job.agent_id) == {}


async def test_the_other_ports_button_checks_a_dns_server_with_no_address(
    db: AsyncSession, job: Job
) -> None:
    job.result = _result({"hostname": "ns.lan", "open_ports": [53, 1883]})
    await db.flush()
    await _press(db, job, "create-checks/bulk-tcp")
    assert set(await _made(db, job.agent_id)) == {"tcp_ns_lan_53", "tcp_ns_lan_1883"}


async def test_two_dns_servers_of_one_name_are_both_checked(
    db: AsyncSession, job: Job
) -> None:
    two = [
        {"ip": f"10.1.0.{last}", "hostname": "dns.lan", "open_ports": [53]}
        for last in (53, 54)
    ]
    job.result = _result(*two)
    await db.flush()
    first = {"ping_dns_lan", "dns_10_1_0_53_53"}
    shown = build_scan_view(_result(*two), first)["scan_hosts"]
    assert [host["all_checks_exist"] for host in shown] == [True, False]
    assert (await _create(db, job, "dns"))["created"] == 2
    asked = {check.nameserver for check in (await _made(db, job.agent_id)).values()}
    assert asked == {"10.1.0.53", "10.1.0.54"}


@pytest.mark.parametrize("port", [53, 8006])
async def test_a_quick_button_makes_no_second_check(
    db: AsyncSession, job: Job, port: int
) -> None:
    """The panel marks what its job's agent has; the button may name another agent."""
    db.add(make_check(agent_id=job.agent_id, display_name=f"tcp_box_lan_{port}"))
    await db.flush()
    (host,) = build_scan_view(_result(HOST), set())["scan_hosts"]
    button = next(each for each in host["quick_checks"] if each["port"] == port)
    await _press(db, job, "quick-create-check", **button["vals"])
    assert set(await _made(db, job.agent_id)) == {f"tcp_box_lan_{port}"}
