"""Checks made from a scan by template: which host and port gets which check, the host's
ping check as parent, names from reverse DNS, and a dry run that agrees and leaves
nothing."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import AgentNotFoundException, ValidationException
from app.crud.check_crud import CheckCRUD
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.admin_job_schema import AdminJobChecks
from app.services.core import check_lookup_core_service
from app.services.core.admin_job_core_service import AdminJobCoreService
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import select, text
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
    nas = {"ip": "10.0.0.10", "hostname": "nas.example.com", "open_ports": [22, 443]}
    job, agent = await _scan(db, [nas])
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


@pytest.mark.parametrize("other", [True, False])
async def test_a_ping_check_that_is_off_is_no_parent(
    db: AsyncSession, other: bool
) -> None:
    """Nothing it depends on could ever quiet a check, or be seen to be down."""
    job, agent = await _scan(
        db, [{"ip": "10.0.0.9", "hostname": None, "open_ports": [22]}]
    )
    for name, enabled in (("a off", False), ("b on", True))[: 1 + other]:
        db.add(
            make_check(
                agent_id=agent,
                display_name=name,
                check_type="ping",
                target="10.0.0.9",
                enabled=enabled,
            )
        )
        await db.flush()
    rules = {"rules": [{"category": "host"}, {"category": "ssh"}]}
    made = await _make(db, job, agent, template=rules)
    assert made["skipped"] == 1
    assert [(c["name"], c["depends_on"]) for c in made["checks"]] == [
        ("ssh_10_0_0_9_22", "b on" if other else None)
    ]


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


async def test_a_host_a_placed_check_covers_is_skipped_and_is_no_parent(
    db: AsyncSession,
) -> None:
    """As a `kind` skips it. A ping check several agents run is down when any of them
    says so: with the services here under it, another site's failure would quiet them."""
    owner, here = make_agent(), make_agent(tags=["site"])
    db.add_all([owner, here])
    await db.flush()
    placed = {"assignment_mode": "replicate", "agent_selector": {"tags": ["site"]}}
    db.add_all(
        [
            make_check(
                agent_id=owner.id,
                display_name="ping_10_0_0_9",
                check_type="ping",
                target="10.0.0.9",
                **placed,
            ),
            make_check(
                agent_id=owner.id,
                display_name="their web",
                check_type="http",
                target="http://10.0.0.9/",
                enabled=False,
                **placed,
            ),
            # The agent's own, placed on others alone: it does not run here.
            make_check(
                agent_id=here.id,
                display_name="away",
                check_type="tcp",
                target="10.0.0.9:22",
                assignment_mode="replicate",
                agent_selector={"tags": ["elsewhere"]},
            ),
        ]
    )
    await db.flush()
    here_id = here.id
    job, _ = await _scan(
        db, [{"ip": "10.0.0.9", "hostname": None, "open_ports": [22, 80]}]
    )
    rules = [{"category": "host"}, {"category": "ssh"}, {"category": "web"}]
    made = await _make(db, job, here_id, template={"rules": rules})
    assert (made["created"], made["skipped"], made["refused"]) == (1, 2, 0), made
    assert [(c["name"], c["depends_on"]) for c in made["checks"]] == [
        ("ssh_10_0_0_9_22", None)
    ]


@pytest.mark.parametrize(
    "how", [{"kind": "ping"}, {"template": {"rules": [{"category": "host"}]}}]
)
async def test_a_dry_run_lists_no_check_another_request_made(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, how: dict[str, Any]
) -> None:
    async with worker_db() as s:
        job, agent = await _scan(s, HOSTS[1:])
        await s.commit()
    make = AdminJobCoreService._make_checks

    async def with_another(*args: Any) -> Any:
        async with worker_db() as other:
            other.add(make_check(agent_id=agent, display_name="theirs"))
            await other.commit()
        return await make(*args)

    monkeypatch.setattr(AdminJobCoreService, "_make_checks", with_another)
    async with worker_db() as s:
        body = {"agent_id": agent, "dry_run": True, **how}
        made = await AdminJobCoreService.create_checks(
            s, job, AdminJobChecks.model_validate(body)
        )
    assert [c.name for c in made.checks] == ["ping_10_0_0_11"]


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_slow_name_holds_up_no_other_write(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """The names are looked up before the lock every import, bulk delete and agent
    delete of the server waits for."""
    async with worker_db() as s:
        job, agent = await _scan(
            s, [{"ip": "10.0.0.8", "hostname": "slow.example", "open_ports": [22]}]
        )
        await s.commit()
    asked, answer = threading.Event(), threading.Event()
    lookup = socket.getaddrinfo

    def slow(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "slow.example":
            return lookup(host, *args, **kwargs)
        asked.set()
        answer.wait(30)
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    rules = [{"category": "host"}, {"category": "ssh"}]
    body = AdminJobChecks.model_validate(
        {"agent_id": agent, "dry_run": dry_run, "template": {"rules": rules}}
    )

    async def create() -> Any:
        async with worker_db() as s:
            made = await AdminJobCoreService.create_checks(s, job, body)
            await s.commit()
            return made

    creating = asyncio.create_task(create())
    try:
        assert await asyncio.to_thread(asked.wait, 20)
        async with worker_db() as other:
            await other.execute(text("SET LOCAL statement_timeout = '5s'"))
            assert await CheckCRUD.hold_bulk_check_writes(other)
    finally:
        answer.set()
    made = await creating
    assert (made.created, made.refused) == (2, 0)


@pytest.mark.parametrize("meanwhile", ["archive", "delete agent", "delete scan"])
async def test_what_goes_while_a_name_is_looked_up(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """An agent archived or deleted by then gets no check; a scan deleted by then was
    read, and its checks are made."""
    async with worker_db() as s:
        job, agent = await _scan(
            s, [{"ip": "10.0.0.8", "hostname": "slow.example", "open_ports": []}]
        )
        await s.commit()
    asked, answer = threading.Event(), threading.Event()
    lookup = socket.getaddrinfo

    def slow(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "slow.example":
            asked.set()
            answer.wait(30)
            raise socket.gaierror("no such name")
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    body = AdminJobChecks.model_validate(
        {"agent_id": agent, "template": {"rules": [{"category": "host"}]}}
    )

    async def create() -> Any:
        async with worker_db() as s:
            made = await AdminJobCoreService.create_checks(s, job, body)
            await s.commit()
            return made

    creating = asyncio.create_task(create())
    try:
        assert await asyncio.to_thread(asked.wait, 20)
        async with worker_db() as other:
            if meanwhile == "archive":
                await AgentCoreService.archive_agent(other, agent)
            elif meanwhile == "delete agent":
                await AgentCoreService.delete_agent(other, agent, actor_is_admin=True)
            else:
                await AdminJobCoreService.delete_job(other, job)
            await other.commit()
    finally:
        answer.set()
        (told,) = await asyncio.gather(creating, return_exceptions=True)
    async with worker_db() as s:
        made = set(await _checks(s, agent))
    if meanwhile == "delete scan":
        assert told.created == 1
        assert made == {"ping_slow_example"}
    else:
        assert isinstance(told, ValidationException | AgentNotFoundException), told
        assert made == set()


async def test_names_that_take_too_long_make_no_check(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, agent = await _scan(
        db, [{"ip": "10.0.0.8", "hostname": "slow.example", "open_ports": []}]
    )
    release = threading.Event()
    lookup = socket.getaddrinfo

    def never(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "slow.example":
            release.wait(30)
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", never)
    monkeypatch.setattr(check_lookup_core_service, "LOOKUPS_SECONDS", 0.3)
    hosts = {"rules": [{"category": "host"}]}
    try:
        said = await _make(db, job, agent, refused=True, template=hosts)
        assert "named_by" in said
        assert await _checks(db, agent) == {}
        made = await _make(db, job, agent, template={**hosts, "named_by": "address"})
        assert made["created"] == 1
    finally:
        release.set()


async def test_a_name_that_leads_where_no_check_may_is_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, agent = await _scan(
        db,
        [
            {"ip": "10.0.0.8", "hostname": "evil.example", "open_ports": [22]},
            {"ip": "10.0.0.9", "hostname": None, "open_ports": []},
        ],
    )
    lookup = socket.getaddrinfo

    def metadata(host: Any, *args: Any, **kwargs: Any) -> Any:
        led_to = "169.254.169.254" if host == "evil.example" else host
        return lookup(led_to, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", metadata)
    rules = [{"category": "host"}, {"category": "ssh"}]
    made = await _make(db, job, agent, template={"rules": rules})
    assert (made["created"], made["refused"]) == (1, 2)
    assert all("169.254.169.254" in error for error in made["errors"])
    assert set(await _checks(db, agent)) == {"ping_10_0_0_9"}


ROOT = Path(__file__).resolve().parents[4]
_SERVICE = {"web": 443, "ssh": 22, "database": 5432, "other": 9100}
_SHOWN_IN = ("docs/guides/second-site.md", "docs/user-guide/admin-api.md")


def _examples(name: str) -> list[dict[str, Any]]:
    """Each template the page shows."""
    blocks = re.findall(r"```json\n(.*?)```", (ROOT / name).read_text(), re.S)
    return [json.loads(block) for block in blocks if '"template"' in block]


@pytest.mark.parametrize("name", _SHOWN_IN)
async def test_each_rule_the_docs_show_makes_the_check_it_should(
    db: AsyncSession, name: str
) -> None:
    (body,) = _examples(name)
    template = body["template"]
    ports = {
        port
        for rule in template["rules"]
        for port in rule.get("ports", [_SERVICE.get(rule.get("category"))])
        if port
    }
    (ip,) = template.get("hosts", ["192.168.1.10"])
    job, agent = await _scan(
        db, [{"ip": ip, "hostname": None, "open_ports": sorted(ports)}]
    )
    made = await _make(
        db, job, agent, template=template, tags=body["tags"], dry_run=body["dry_run"]
    )
    assert (made["created"], made["refused"]) == (len(template["rules"]), 0), made
    targets = {check["target"] for check in made["checks"]}
    other = {f"{ip}:9100"} if _SERVICE["other"] in ports else set[str]()
    assert (
        targets == {ip, f"{ip}:22", f"https://{ip}:443", f"https://{ip}:8006"} | other
    )


async def test_a_dns_server_is_asked_unless_the_rule_says_tcp(
    db: AsyncSession,
) -> None:
    named = {"ip": "10.0.0.53", "hostname": "ns.example.com", "open_ports": [53, 1883]}
    job, agent = await _scan(db, [named])
    rules = [{"category": "host"}, {"category": "other", "tags": ["infra"]}]
    template = {"rules": rules}

    told = await _make(db, job, agent, template=template, dry_run=True)
    made = await _make(db, job, agent, template=template)

    assert {**told, "dry_run": None} == {**made, "dry_run": None}
    checks = await _checks(db, agent)
    assert set(checks) == {
        "ping_ns_example_com",
        "dns_10_0_0_53_53",
        "tcp_ns_example_com_1883",
    }
    dns = checks["dns_10_0_0_53_53"]
    assert (dns.check_type, dns.target) == ("dns", "example.com")
    assert (dns.nameserver, dns.record_type) == ("10.0.0.53", "A")
    assert (dns.tags, dns.depends_on_check_id) == (
        ["infra"],
        checks["ping_ns_example_com"].id,
    )

    # The kind that makes the same check passes it over, as the template does its own.
    for body in ({"template": template}, {"kind": "dns"}):
        assert (await _make(db, job, agent, **body))["created"] == 0

    asked = {"rules": [{"ports": [53], "check_type": "tcp"}]}
    assert (await _make(db, job, agent, template=asked))["created"] == 1
    assert (await _checks(db, agent))["tcp_ns_example_com_53"].check_type == "tcp"


async def test_a_dns_server_known_by_name_alone_gets_a_tcp_check(
    db: AsyncSession,
) -> None:
    job, agent = await _scan(
        db, [{"ip": None, "hostname": "ns.example.com", "open_ports": [53]}]
    )
    await _make(db, job, agent, template={"rules": [{"category": "other"}]})
    checks = await _checks(db, agent)
    assert {name: c.check_type for name, c in checks.items()} == {
        "tcp_ns_example_com_53": "tcp"
    }


async def test_a_tcp_check_of_a_known_service_stands_for_its_own(
    db: AsyncSession,
) -> None:
    host = {"ip": "10.0.0.8", "hostname": None, "open_ports": [8006, 53]}
    job, agent = await _scan(db, [host])
    db.add_all(
        make_check(
            agent_id=agent,
            display_name=f"tcp_10_0_0_8_{port}",
            check_type="tcp",
            target=f"10.0.0.8:{port}",
        )
        for port in (8006, 53)
    )
    await db.flush()
    by_category = {"rules": [{"category": "web"}, {"category": "other"}]}
    left = await _make(db, job, agent, template=by_category)
    assert (left["created"], left["skipped"]) == (0, 2)

    # A rule that names the type asks for that check, whatever else watches the port.
    named = {"rules": [{"ports": [8006], "check_type": "http"}]}
    made = await _make(db, job, agent, template=named)
    assert [check["target"] for check in made["checks"]] == ["https://10.0.0.8:8006"]


async def test_the_name_a_dns_check_asks_for_is_looked_up_before_anything_is_held(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[str] = []

    def getaddrinfo(host: str, *_: Any, **__: Any) -> list[Any]:
        looked_up.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    hosts = [
        {"ip": f"10.0.0.{n}", "hostname": None, "open_ports": [53]} for n in range(1, 6)
    ]
    job, agent = await _scan(db, hosts)
    made = await _make(db, job, agent, template={"rules": [{"category": "other"}]})
    assert made["created"] == 5
    assert looked_up.count("example.com") == 1


async def test_a_rule_names_its_scheme(db: AsyncSession) -> None:
    job, agent = await _scan(
        db, [{"ip": "10.0.0.9", "hostname": None, "open_ports": [80, 443, 9443]}]
    )
    rules: list[dict[str, Any]] = [
        {"ports": [9443], "check_type": "http", "scheme": "https"},
        {"ports": [443], "check_type": "http", "scheme": "http"},
        {"category": "web"},
    ]
    made = await _make(db, job, agent, template={"rules": rules}, dry_run=True)
    assert {c["target"] for c in made["checks"]} == {
        "http://10.0.0.9:80",
        "http://10.0.0.9:443",
        "https://10.0.0.9:9443",
    }
    ssh = {"rules": [{"category": "ssh", "scheme": "https"}]}
    assert "scheme" in await _make(db, job, agent, refused=True, template=ssh)
