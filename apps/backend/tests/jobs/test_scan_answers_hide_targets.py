"""What a scan's answers say of a check's host is what the check's own page shows a
viewer: an address or a name, never the rest of a stored target."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.check_reach import one_host, reach_of
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.target_origin import target_origin
from app.main import app
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

SECRET = "sEcReT123"

# Stored values with a credential where each type can hold one, some that no write
# takes today and an older release stored.
ODD: list[tuple[str, dict[str, Any]]] = [
    ("dns", {"nameserver": f"https://dns.nextdns.io/{SECRET}"}),
    ("dns", {"nameserver": f"https://{SECRET}@dns.example/dns-query"}),
    ("dns", {"nameserver": f"tls://dns.example#{SECRET}"}),
    ("dns", {"nameserver": f"10.0.0.53%{SECRET}"}),
    ("dns", {"nameserver": f"10.0.0.53 {SECRET}"}),
    ("http", {"target": f"https://u:{SECRET}@app.lan/{SECRET}?t={SECRET}"}),
    ("http", {"target": f"https://app.lan/{SECRET}@x"}),
    ("http", {"target": f"app.lan/{SECRET}"}),
    ("json", {"target": f"https://app.lan;{SECRET}"}),
    ("http", {"target": "https://app.lan", "connect_to": f"{SECRET}@10.0.0.9:1"}),
    ("ping", {"target": f"app.lan/{SECRET}"}),
    ("ping", {"target": f"fe80::1%{SECRET}"}),
    ("ping", {"target": f"app.lan {SECRET}"}),
    ("tcp", {"target": f"u:{SECRET}@db.lan:22"}),
    ("tcp", {"target": f"db.lan {SECRET}:22"}),
    ("tcp", {"target": f"u:{SECRET}:db.lan:22"}),
    ("synthetic", {"target": f"https://app.lan/{SECRET}"}),
    ("mysql", {"connection_string": f"mysql://u:{SECRET}@db.lan/x?p={SECRET}"}),
    ("mysql", {"target": f"Server=db.lan;Pwd={SECRET}"}),
    ("postgres", {"connection_string": f"host=db.lan password={SECRET}"}),
    ("postgres", {"connection_string": f"password='a host={SECRET}' dbname=x"}),
    ("postgres", {"target": f"postgresql://u:{SECRET}/x@db.lan/y"}),
]
IDS = [f"{kind}-{n}" for n, (kind, _) in enumerate(ODD)]


def _fields(values: dict[str, Any]) -> dict[str, Any]:
    config = {key: value for key, value in values.items() if key != "target"}
    return {
        "target": values.get("target", "example.com"),
        "check_config": config or None,
    }


@pytest.mark.unit
@pytest.mark.parametrize(("kind", "values"), ODD, ids=IDS)
def test_a_checks_host_holds_nothing_its_page_hides(
    kind: str, values: dict[str, Any]
) -> None:
    reach = reach_of(Check(display_name="c", check_type=kind, **_fields(values)))
    if reach is None:
        return
    assert SECRET.lower() not in reach.host.lower()
    # As the check's page shows it, or an address alone.
    assert target_origin(reach.host).strip("[]") == reach.host


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [f"https://a.lan/{SECRET}", f"u:{SECRET}@a.lan", f"a.lan/{SECRET}", "a b", "a:22"],
)
def test_what_is_no_plain_host_is_none(text: str) -> None:
    assert one_host(text) is None


async def _viewer(db: AsyncSession, tool: str, arguments: dict[str, Any]) -> Any:
    _, token = await make_mcp_token(db, "viewer", ["checks:read", "jobs:read"])
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


@pytest.mark.integration
async def test_no_answer_of_a_scan_shows_a_viewer_a_credential(
    db: AsyncSession,
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()

    async def add(name: str, kind: str, target: str, **more: Any) -> UUID:
        check = make_check(
            agent_id=agent.id, display_name=name, check_type=kind, target=target, **more
        )
        db.add(check)
        await db.flush()
        return check.id

    ping = await add("router", "ping", "10.0.0.1")
    for number, (kind, values) in enumerate(ODD):
        fields = _fields(values)
        # Under a parent elsewhere, on its own, and as a parent.
        await add(f"under {number}", kind, **fields, depends_on_check_id=ping)
        await add(f"alone {number}", kind, **fields, enabled=number % 2 == 0)
        if kind == "ping":
            odd = await add(f"odd ping {number}", kind, **fields)
            await add(f"x {number}", "tcp", "10.0.0.2:22", depends_on_check_id=odd)
    job = Job(
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent.id,
        status=JobStatus.COMPLETED,
        params={},
        result={
            "discovered_hosts": [
                {"ip": "10.0.0.9", "hostname": "app.lan", "open_ports": [80, 443]},
                {"ip": "10.0.0.10", "hostname": "db.lan.example", "open_ports": [22]},
            ]
        },
    )
    db.add(job)
    await db.flush()

    parents = await _viewer(db, "suggest_check_parents", {})
    assert SECRET.lower() not in str(parents).lower()
    assert parents["parent_unsure"]
    coverage = await _viewer(db, "get_scan_coverage", {"job_id": str(job.id)})
    assert SECRET.lower() not in str(coverage).lower()
    assert coverage["hosts"]

    # The admin API's answers are the same, and what makes checks is not a viewer's.
    _, token = await make_mcp_token(db, "viewer", ["*"])
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        admin = "/api/v1/admin"
        for path in (
            "checks/suggested-parents",
            f"checks/suggested-parents?agent_id={agent.id}",
            f"jobs/{job.id}/coverage",
            f"jobs/{job.id}",
            "jobs",
            "agents/install",
        ):
            answer = await client.get(f"{admin}/{path}")
            assert answer.status_code == 200, answer.text
            assert SECRET.lower() not in answer.text.lower(), path
        ids = {"check_ids": [str(ping)], "dry_run": True}
        into = {"agent_id": str(agent.id), "dry_run": True}
        for path, body in (
            *((f"checks/bulk/{do}", ids) for do in ("enable", "disable", "delete")),
            ("checks/bulk/modify", {**ids, "interval_seconds": 90}),
            ("checks/bulk/create", {**into, "items": [{"url": "tcp://127.0.0.1:1"}]}),
            (f"jobs/{job.id}/checks", {**into, "kind": "ssh"}),
            (
                f"agents/{agent.id}/checks/import",
                {"checks": [{"name": "c", "check_type": "ping", "target": "a.lan"}]},
            ),
        ):
            refused = await client.post(f"{admin}/{path}", json=body)
            assert refused.status_code == 403, f"{path}: {refused.text}"
