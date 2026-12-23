"""A check's `port` is honoured or refused by every path that writes a check.

A TCP check is stored as `host:port`, what the agent connects to. A separate
`port` goes into that target; a TCP check with no port, or with two that differ,
is refused with the fix named; and a type that never reads `port` refuses it.
A check already stored without a port still loads and is edited.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.check_port import tcp_target
from app.core.config import settings
from app.core.exceptions import ValidationException
from app.main import app
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.models.check_model import Check
from app.models.job_model import Job
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.job_to_check_core_service import (
    BulkCheckParams,
    JobToCheckCoreService,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
HOST = "192.0.2.10"


@pytest_asyncio.fixture
async def agent_id(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


@pytest_asyncio.fixture
async def token(db: AsyncSession) -> str:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    return plaintext


@pytest_asyncio.fixture
async def api(token: str) -> AsyncIterator[AsyncClient]:
    rate_limit.limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        yield c
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c


async def _stored(db: AsyncSession, agent_id: UUID, **fields: Any) -> Check:
    check = make_check(
        agent_id=agent_id, **{"check_type": "tcp", "target": f"{HOST}:22", **fields}
    )
    db.add(check)
    await db.flush()
    return check


def _new(**fields: Any) -> dict[str, Any]:
    return {"display_name": "c", "check_type": "tcp", "target": HOST, **fields}


# --- the rule -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "port", "stored"),
    [
        (HOST, 8007, f"{HOST}:8007"),
        (f"{HOST}:8007", None, f"{HOST}:8007"),
        (f"{HOST}:8007", 8007, f"{HOST}:8007"),
        ("db.example.com", 5432, "db.example.com:5432"),
        ("tcp://db.example.com:5432", None, "db.example.com:5432"),
        ("::1", 443, "[::1]:443"),
        ("[::1]", 443, "[::1]:443"),
        ("[2001:db8::1]:443", None, "[2001:db8::1]:443"),
    ],
)
def test_a_tcp_target_is_stored_as_host_and_port(
    target: str, port: int | None, stored: str
) -> None:
    assert tcp_target(target, port) == stored


@pytest.mark.parametrize(
    ("target", "port", "says"),
    [
        (HOST, None, "needs a port"),
        ("::1", None, "needs a port"),
        ("2001:db8::1:443", None, "needs a port"),  # an address of its own
        (f"{HOST}:22", 8007, "names port 22 and `port` says 8007"),
        ("[::1]:22", 8007, "names port 22 and `port` says 8007"),
        (f"{HOST}:0", None, "from 1 to 65535"),
        (f"{HOST}:65536", None, "from 1 to 65535"),
        (f"{HOST}:http", None, "from 1 to 65535"),
        ("[nope]:22", None, "IPv6 address"),
        (":22", None, "host and a port alone"),
        ("http://h/", 80, "host and a port alone"),
        ("u:s3cret@h", 80, "host and a port alone"),
        ("tcp://h:80/s3cret", None, "host and a port alone"),
        ("u@h:80", None, "host and a port alone"),
        ("a" * 510, 8007, "over 512 characters"),
    ],
)
def test_a_tcp_target_the_agent_could_not_use_is_refused(
    target: str, port: int | None, says: str
) -> None:
    with pytest.raises(ValidationException) as refused:
        tcp_target(target, port)
    assert says in str(refused.value)
    assert "s3cret" not in str(refused.value)


# --- create -------------------------------------------------------------------


async def test_the_admin_api_puts_a_port_in_the_target(
    api: AsyncClient, agent_id: UUID
) -> None:
    made = await api.post(CHECKS, json=_new(agent_id=str(agent_id), port=8007))
    assert made.status_code == 201, made.text
    assert api_body(made)["target"] == f"{HOST}:8007"


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ({}, "host:port"),
        ({"target": f"{HOST}:22", "port": 8007}, "send one of them"),
        ({"check_type": "ping", "port": 80}, "not used by a ping check"),
        (
            {"check_type": "http", "target": f"http://{HOST}/", "port": 8443},
            "in the target URL",
        ),
        (
            {"check_type": "json", "target": f"http://{HOST}/", "port": 8443},
            "in the target URL",
        ),
        (
            {"check_type": "mysql", "target": f"mysql://u@{HOST}/d", "port": 3307},
            "in the connection string",
        ),
        (
            {"check_type": "postgres", "target": f"postgres://{HOST}/d", "port": 1},
            "in the connection string",
        ),
    ],
)
async def test_the_admin_api_refuses_a_port_it_would_drop(
    api: AsyncClient, agent_id: UUID, fields: dict[str, Any], says: str
) -> None:
    refused = await api.post(CHECKS, json=_new(agent_id=str(agent_id), **fields))
    assert refused.status_code == 422, refused.text
    assert says in refused.json()["message"]


async def test_a_dns_check_keeps_its_nameservers_port(
    db: AsyncSession, agent_id: UUID
) -> None:
    check = await CheckCoreService.create_check(
        db,
        agent_id,
        CheckCreate(
            display_name="d",
            check_type="dns",
            target="example.com",
            record_type="A",
            nameserver=HOST,
            port=5353,
        ),
    )
    assert (check.target, check.port) == ("example.com", 5353)


async def test_an_mcp_client_is_told_the_fix_and_its_port_is_kept(
    token: str, agent_id: UUID
) -> None:
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    mounted = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )

    async def create(client: AsyncClient, **fields: Any) -> dict[str, Any]:
        response = await client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_check",
                    "arguments": _new(agent_id=str(agent_id), **fields),
                },
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        result: dict[str, Any] = response.json()["result"]
        return result

    async with (
        manager.run(),
        AsyncClient(
            transport=ASGITransport(app=mounted), base_url="http://testserver"
        ) as client,
    ):
        refused = await create(client)
        made = await create(client, port=8007)

    assert refused["isError"] is True
    assert "host:port" in refused["content"][0]["text"]
    assert not made.get("isError"), made
    assert f'"{HOST}:8007"' in made["content"][0]["text"]


# --- edit ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "change", "target"),
    [
        # A port alone takes the place of the stored one.
        ({}, {"port": 8007}, f"{HOST}:8007"),
        ({"target": "[::1]:22"}, {"port": 8007}, "[::1]:8007"),
        ({"target": HOST}, {"port": 8007}, f"{HOST}:8007"),
        # Read as the agent reads it: the address and the port behind it.
        ({"target": "2001:db8::1:443"}, {"port": 8007}, "[2001:db8::1]:8007"),
        ({}, {"target": "192.0.2.11", "port": 8007}, "192.0.2.11:8007"),
        ({}, {"target": "192.0.2.11:80"}, "192.0.2.11:80"),
        # A retype.
        (
            {"check_type": "ping", "target": HOST},
            {"check_type": "tcp", "port": 8007},
            f"{HOST}:8007",
        ),
        (
            {"check_type": "http", "target": f"http://{HOST}/"},
            {"check_type": "tcp", "target": f"{HOST}:80"},
            f"{HOST}:80",
        ),
        # A bare IPv6 address is that address: nothing of it is a port.
        (
            {"check_type": "ping", "target": "2001:db8::1:22"},
            {"check_type": "tcp", "port": 8007},
            "[2001:db8::1:22]:8007",
        ),
        ({"target": "2001:db8::a9fe"}, {"port": 8007}, "[2001:db8::a9fe]:8007"),
    ],
)
async def test_an_edit_stores_the_port_in_the_target(
    db: AsyncSession,
    api: AsyncClient,
    agent_id: UUID,
    stored: dict[str, Any],
    change: dict[str, Any],
    target: str,
) -> None:
    check = await _stored(db, agent_id, **stored)
    changed = await api.patch(f"{CHECKS}/{check.id}", json=change)
    assert changed.status_code == 200, changed.text
    assert (api_body(changed)["target"], api_body(changed)["port"]) == (target, None)


@pytest.mark.parametrize(
    ("stored", "change", "says"),
    [
        ({}, {"target": "192.0.2.11"}, "needs a port"),
        ({}, {"target": f"{HOST}:22", "port": 8007}, "send one of them"),
        (
            {"check_type": "ping", "target": HOST},
            {"check_type": "tcp"},
            "needs a port",
        ),
        # The nameserver's port is not the port of the check it becomes.
        (
            {"check_type": "dns", "target": HOST, "check_config": {"port": 5353}},
            {"check_type": "tcp"},
            "needs a port",
        ),
        ({"check_type": "ping", "target": HOST}, {"port": 80}, "not used by a ping"),
        ({}, {"check_type": "ping", "port": 80}, "not used by a ping"),
        # A ping check's `h:22` never was a port the agent used.
        (
            {"check_type": "ping"},
            {"check_type": "tcp", "port": 8007},
            "send one of them",
        ),
    ],
)
async def test_an_edit_that_would_lose_the_port_is_refused(
    db: AsyncSession,
    api: AsyncClient,
    agent_id: UUID,
    stored: dict[str, Any],
    change: dict[str, Any],
    says: str,
) -> None:
    check = await _stored(db, agent_id, **stored)
    before = check.target
    refused = await api.patch(f"{CHECKS}/{check.id}", json=change)
    assert refused.status_code == 422, refused.text
    assert says in refused.json()["message"]
    await db.refresh(check)
    assert check.target == before


async def test_a_check_stored_without_a_port_is_read_and_edited(
    db: AsyncSession, api: AsyncClient, web: AsyncClient, agent_id: UUID
) -> None:
    check = await _stored(db, agent_id, target=HOST, display_name="old")

    assert api_body(await api.get(f"{CHECKS}/{check.id}"))["target"] == HOST
    panel = await web.get(
        f"/checks/{check.id}/edit-form", headers={"HX-Request": "true"}
    )
    assert panel.status_code == 200, panel.text[:300]
    renamed = await api.patch(
        f"{CHECKS}/{check.id}", json={"display_name": "new", "target": HOST}
    )
    assert renamed.status_code == 200, renamed.text
    disabled = await api.post(f"{CHECKS}/{check.id}/disable")
    assert disabled.status_code == 200, disabled.text


# --- clone, bulk, import, scan --------------------------------------------------


@pytest.mark.parametrize(
    ("source", "overrides", "target"),
    [
        ({}, {}, f"{HOST}:22"),
        ({"target": "2001:db8::1:443"}, {}, "[2001:db8::1]:443"),
        ({}, {"port": 8007}, f"{HOST}:8007"),
        ({}, {"target": "192.0.2.11", "port": 8007}, "192.0.2.11:8007"),
        ({"target": HOST}, {"port": 8007}, f"{HOST}:8007"),
    ],
)
async def test_a_clone_stores_the_port_in_the_target(
    db: AsyncSession,
    agent_id: UUID,
    source: dict[str, Any],
    overrides: dict[str, Any],
    target: str,
) -> None:
    check = await _stored(db, agent_id, **source)
    clone = await CheckCoreService.clone_check(
        db, check.id, agent_id, CheckUpdate(display_name="clone", **overrides)
    )
    assert clone.target == target


async def test_a_clone_of_a_dns_check_keeps_its_port_only_as_a_dns_check(
    db: AsyncSession, agent_id: UUID
) -> None:
    source = await _stored(
        db,
        agent_id,
        check_type="dns",
        target=HOST,
        check_config={"port": 5353, "record_type": "A"},
    )
    clone = await CheckCoreService.clone_check(
        db, source.id, agent_id, CheckUpdate(display_name="clone")
    )
    assert clone.port == 5353
    ping = await CheckCoreService.clone_check(
        db, source.id, agent_id, CheckUpdate(display_name="ping", check_type="ping")
    )
    assert (ping.target, ping.port) == (HOST, None)
    with pytest.raises(ValidationException, match="needs a port"):
        await CheckCoreService.clone_check(
            db, source.id, agent_id, CheckUpdate(display_name="tcp", check_type="tcp")
        )


async def test_a_bulk_create_reads_tcp_urls_and_refuses_one_without_a_port(
    db: AsyncSession, agent_id: UUID
) -> None:
    outcome = await CheckCoreService.bulk_create_checks(
        db,
        agent_id,
        [
            BulkCheckCreateRequest(url=f"tcp://{HOST}:22"),
            BulkCheckCreateRequest(url=f"tcp://{HOST}"),
        ],
    )
    made, refused = outcome.results
    assert made.check_id is not None, made
    check = await db.get(Check, made.check_id)
    assert check is not None and check.target == f"{HOST}:22"
    assert refused.check_id is None
    assert refused.error is not None and "needs a port" in refused.error


async def test_an_import_puts_an_entrys_port_in_its_target(
    db: AsyncSession, agent_id: UUID
) -> None:
    kept = await _stored(db, agent_id, display_name="kept", target=HOST)
    entries = [
        {"name": "made", "check_type": "tcp", "target": HOST, "port": 8007},
        {"name": "bare", "check_type": "tcp", "target": HOST},
        {"name": "ping", "check_type": "ping", "target": HOST, "port": 80},
        {"name": "kept", "check_type": "tcp", "target": HOST, "port": 22},
    ]
    outcome = await CheckTransferCoreService.bulk_import_checks(
        db, agent_id, entries, overwrite=True, actor_is_admin=True
    )
    assert (outcome["created"], outcome["updated"]) == (1, 1), outcome
    assert {e["check"]: e["error"] for e in outcome["errors"]}.keys() == {
        "bare",
        "ping",
    }
    targets = {
        c.display_name: c.target
        for c in await CheckCoreService.list_checks_for_agent(db, agent_id)
    }
    assert targets == {"made": f"{HOST}:8007", "kept": f"{HOST}:22"}
    await db.refresh(kept)


async def test_checks_from_a_scan_are_stored_as_host_and_port(
    db: AsyncSession, agent_id: UUID
) -> None:
    job = Job(
        job_type="network_scan",
        status="completed",
        agent_id=agent_id,
        params={"target": "192.0.2.0/24"},
        result={
            "discovered_hosts": [{"ip": HOST, "open_ports": [22, 5432]}],
            "scan_params": {"ports": [22, 5432]},
        },
    )
    db.add(job)
    await db.flush()
    params = BulkCheckParams(
        agent_id=agent_id, interval=60, timeout=5, retry_attempts=0, tags=[]
    )
    await JobToCheckCoreService.create_ssh_checks_from_job(db, job.id, params)
    await JobToCheckCoreService.create_database_checks_from_job(db, job.id, params)
    checks = await CheckCoreService.list_checks_for_agent(db, agent_id)
    assert {c.target for c in checks} == {f"{HOST}:22", f"{HOST}:5432"}


# --- the web forms --------------------------------------------------------------


def _form(agent_id: UUID, **fields: str) -> dict[str, str]:
    """What a panel posts: the DNS panel's port is in it for every type."""
    return {
        "agent_id": str(agent_id),
        "check_type": "tcp",
        "display_name": "web",
        "target": f"{HOST}:22",
        "interval": "60",
        "timeout_seconds": "10",
        "retry_attempts": "0",
        "retry_interval_seconds": "30",
        "assignment_mode": "manual",
        "port": "53",
        **fields,
    }


async def test_the_web_forms_hidden_dns_port_is_not_another_types(
    db: AsyncSession, web: AsyncClient, agent_id: UUID
) -> None:
    hx = {"HX-Request": "true"}
    for name, check_type, target in (
        ("a", "tcp", f"{HOST}:22"),
        ("b", "ping", HOST),
        ("c", "http", f"http://{HOST}/"),
    ):
        form = _form(agent_id, display_name=name, check_type=check_type, target=target)
        made = await web.post("/checks/create", data=form, headers=hx)
        assert made.status_code == 200, (name, made.text[:300])
    checks = {
        c.display_name: c
        for c in await CheckCoreService.list_checks_for_agent(db, agent_id)
    }
    assert checks["a"].target == f"{HOST}:22"

    edit = _form(agent_id, display_name="a", target=f"{HOST}:2222")
    saved = await web.post(f"/checks/{checks['a'].id}/update", data=edit, headers=hx)
    assert saved.status_code == 200, saved.text[:300]
    clone = _form(agent_id, display_name="d", target=f"{HOST}:2222")
    cloned = await web.post(f"/checks/{checks['a'].id}/clone", data=clone, headers=hx)
    assert cloned.status_code == 200, cloned.text[:300]
    await db.refresh(checks["a"])
    assert checks["a"].target == f"{HOST}:2222"


async def test_the_web_form_says_a_tcp_target_needs_a_port(
    web: AsyncClient, agent_id: UUID
) -> None:
    refused: httpx.Response = await web.post(
        "/checks/create",
        data=_form(agent_id, target=HOST),
        headers={"HX-Request": "true"},
    )
    assert refused.status_code == 422, refused.text[:300]
    said = json.dumps(dict(refused.headers)) + refused.text
    assert "needs%20a%20port" in said or "needs a port" in said, said[:500]


async def test_the_web_dns_forms_port_is_kept(
    db: AsyncSession, web: AsyncClient, agent_id: UUID
) -> None:
    form = _form(
        agent_id,
        check_type="dns",
        target="example.com",
        record_type="A",
        nameserver=HOST,
        port="5353",
    )
    hx = {"HX-Request": "true"}
    made = await web.post("/checks/create", data=form, headers=hx)
    assert made.status_code == 200, made.text[:300]
    (check,) = await CheckCoreService.list_checks_for_agent(db, agent_id)
    assert check.port == 5353
    saved = await web.post(
        f"/checks/{check.id}/update", data={**form, "port": "5354"}, headers=hx
    )
    assert saved.status_code == 200, saved.text[:300]
    await db.refresh(check)
    assert check.port == 5354
