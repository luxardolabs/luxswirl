"""The MCP surface over real HTTP, end to end (the wire tier ported from LuxWX).

    HTTP → MCPAuthMiddleware → StreamableHTTPSessionManager → call_tool → handler → DB
                                                                         → JSON-RPC body

The assertions are made against the WIRE BODY, not a handler's return value: the
transaction lifecycle, serialisation and error flags live at or above the dispatch
boundary, which direct handler calls cannot reach.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.core import rate_limit
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.models.check_model import Check
from app.models.enum_model import (
    JobStatus,
    JobType,
    MaintenanceJobKind,
    MaintenanceJobStatus,
)
from app.models.job_model import Job
from app.models.maintenance_job_model import MaintenanceJob
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport
from limits import RateLimitItemPerMinute
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

pytestmark = pytest.mark.integration

SECRET = "S3cret-Pw"


@asynccontextmanager
async def wire_client() -> AsyncIterator[httpx.AsyncClient]:
    """The real MCP ASGI app, mounted exactly as app.main mounts it.

    Entered PER TEST: the session manager's `run()` opens a task group that must be
    exited in the task that entered it, and runs once per instance.
    """
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as http_client,
    ):
        yield http_client


async def _token(db: AsyncSession, role: str, scopes: list[str]) -> str:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=f"mcp-{role}", scopes=scopes)
    )
    return plaintext


def _rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def _call(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return _rpc("tools/call", {"name": tool, "arguments": arguments or {}})


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def _result(response: httpx.Response) -> dict[str, Any]:
    body = api_body(response)
    assert "result" in body, body
    result: dict[str, Any] = body["result"]
    return result


def _payload(response: httpx.Response) -> Any:
    """The tool's JSON payload, unwrapped from the JSON-RPC envelope."""
    result = _result(response)
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


async def _agent(db: AsyncSession) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent.id


async def _last_call(db: AsyncSession, tool: str) -> MCPToolCall | None:
    db.expire_all()
    return (
        await db.scalars(
            select(MCPToolCall)
            .where(MCPToolCall.tool_name == tool)
            .order_by(MCPToolCall.created_at.desc())
        )
    ).first()


# ── Authentication ──────────────────────────────────────────────────────────


async def test_no_token_is_a_bearer_challenge() -> None:
    async with wire_client() as client:
        response = await client.post("/mcp/", json=_rpc("tools/list"))
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


async def test_an_unknown_or_revoked_token_is_refused_alike(db: AsyncSession) -> None:
    token = await _token(db, "admin", ["*"])
    principal = await ApiTokenCoreService.authenticate(db, token)
    assert principal is not None
    await ApiTokenCoreService.revoke_token(
        db, principal.token_id, principal.user.id, principal.user.role
    )
    async with wire_client() as client:
        unknown = await client.post(
            "/mcp/", headers=_headers("lsw_" + "x" * 43), json=_rpc("tools/list")
        )
        revoked = await client.post(
            "/mcp/", headers=_headers(token), json=_rpc("tools/list")
        )
    assert unknown.status_code == revoked.status_code == 401
    assert api_body(unknown) == api_body(revoked)
    assert "invalid_token" in revoked.headers["www-authenticate"]


@pytest.mark.parametrize(
    ("headers", "said"),
    [
        ({}, "No API token was sent"),
        ({"Authorization": "Bearer "}, "No API token was sent"),
        ({"Authorization": "lsw_no_scheme"}, "not as 'Authorization: Bearer"),
    ],
)
async def test_a_request_with_no_token_is_told_none_was_sent(
    headers: dict[str, str], said: str
) -> None:
    async with wire_client() as client:
        response = await client.post("/mcp/", headers=headers, json=_rpc("tools/list"))
    assert response.status_code == 401
    assert said in api_body(response)["error"]
    assert response.headers["www-authenticate"] == 'Bearer realm="luxswirl-mcp"'


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer lsw_" + "x" * 43},
        {"Authorization": "Bearer some-other-token"},
        {"X-API-Key": "some-other-token"},
    ],
)
async def test_a_refused_token_is_told_it_was_sent_and_refused(
    db: AsyncSession, headers: dict[str, str]
) -> None:
    async with wire_client() as client:
        response = await client.post("/mcp/", headers=headers, json=_rpc("tools/list"))
    assert response.status_code == 401
    assert "The API token sent is not accepted" in api_body(response)["error"]
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


async def test_a_registration_key_is_named_as_one_whether_or_not_it_exists(
    db: AsyncSession,
) -> None:
    _, real = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="office"), created_by="tests"
    )
    answers = []
    async with wire_client() as client:
        for sent in (
            {"Authorization": f"Bearer {real}"},
            {"Authorization": "Bearer luxswirl_rk_" + "0" * 32},
            {"X-API-Key": real},
        ):
            response = await client.post("/mcp/", headers=sent, json=_rpc("tools/list"))
            assert response.status_code == 401
            answers.append((api_body(response), response.headers["www-authenticate"]))
    assert answers[0] == answers[1] == answers[2]
    assert "registration key" in answers[0][0]["error"]
    assert "My Account" in answers[0][0]["error"]
    assert real not in str(answers)


async def test_oauth_discovery_probes_get_404() -> None:
    async with wire_client() as client:
        response = await client.get("/mcp/.well-known/oauth-authorization-server")
    assert response.status_code == 404


async def test_a_token_over_its_call_budget_is_throttled(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = await _token(db, "viewer", ["*:read"])
    monkeypatch.setattr(
        rate_limit.mcp_token_calls, "limits", (RateLimitItemPerMinute(2),)
    )
    async with wire_client() as client:
        codes = [
            (
                await client.post(
                    "/mcp/", headers=_headers(token), json=_call("whoami")
                )
            ).status_code
            for _ in range(3)
        ]
    assert codes == [200, 200, 429]


# ── What a token sees and may call ──────────────────────────────────────────


async def _tool_names(token: str) -> set[str]:
    async with wire_client() as client:
        response = await client.post(
            "/mcp/", headers=_headers(token), json=_rpc("tools/list")
        )
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in _result(response)["tools"]}


async def test_tools_listed_are_those_the_role_and_scopes_allow(
    db: AsyncSession,
) -> None:
    editor_full = await _tool_names(await _token(db, "editor", ["*"]))
    editor_read = await _tool_names(await _token(db, "editor", ["*:read"]))
    viewer_full = await _tool_names(await _token(db, "viewer", ["*"]))
    checks_only = await _tool_names(await _token(db, "editor", ["checks:read"]))

    assert {"create_check", "create_job", "snooze_alert_check"} <= editor_full
    assert "create_check" not in editor_read
    assert "snooze_alert_check" not in editor_read
    assert "list_checks" in editor_read
    # A viewer's role allows a snooze, never a create.
    assert "snooze_alert_check" in viewer_full
    assert "create_check" not in viewer_full
    assert checks_only == {
        "whoami",
        "list_checks",
        "get_check",
        "get_check_result",
        "get_check_run",
        "get_check_results",
        "get_check_artifact",
        "get_check_history",
        "get_check_summary",
        "list_check_dependents",
        "count_checks",
        "recurring_outages",
        "search_failed_results",
        "uptime_report",
        "list_heartbeats",
        "get_heartbeat",
        "export_heartbeat",
        "preview_heartbeat_schedule",
        "list_heartbeat_calls",
        "get_heartbeat_call",
        "list_heartbeat_runs",
        "list_heartbeat_groups",
        "get_heartbeat_group",
        "list_scripts",
        "get_script",
    }


async def test_whoami_reports_the_token_s_access(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["checks:*"])
    async with wire_client() as client:
        response = await client.post(
            "/mcp/", headers=_headers(token), json=_call("whoami")
        )
    payload = _payload(response)
    assert payload["role"] == "editor"
    assert payload["scopes"] == ["checks:*"]
    assert "create_check" in payload["tools"]
    assert "list_agents" not in payload["tools"]


# ── Calls ───────────────────────────────────────────────────────────────────


async def test_an_editor_creates_a_check_over_the_wire(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "create_check",
                {
                    "agent_id": str(agent_id),
                    "display_name": "api-health",
                    "check_type": "http",
                    "target": "https://api.example.test/health",
                },
            ),
        )
    payload = _payload(response)
    assert payload["display_name"] == "api-health"
    db.expire_all()
    assert await db.get(Check, UUID(payload["id"])) is not None
    assert "object at 0x" not in response.text, "a Python repr reached the wire"


@pytest.mark.parametrize(
    ("role", "scopes", "says"),
    [
        ("viewer", ["*"], "editor role"),
        ("editor", ["*:read"], "checks:write"),
    ],
)
async def test_a_call_the_token_may_not_make_is_forbidden_and_audited(
    db: AsyncSession, role: str, scopes: list[str], says: str
) -> None:
    token = await _token(db, role, scopes)
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "create_check",
                {
                    "agent_id": str(agent_id),
                    "display_name": "nope",
                    "check_type": "http",
                    "target": "https://nope.test",
                },
            ),
        )
    result = _result(response)
    assert result["isError"] is True
    assert "FORBIDDEN" in result["content"][0]["text"]
    assert says in result["content"][0]["text"]
    db.expire_all()
    made = (await db.scalars(select(Check).where(Check.agent_id == agent_id))).all()
    assert made == []
    row = await _last_call(db, "create_check")
    assert row is not None and row.success is False and row.denial_code is not None


async def test_an_editor_cannot_create_a_synthetic_check(db: AsyncSession) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "create_check",
                {
                    "agent_id": str(agent_id),
                    "display_name": "browser",
                    "check_type": "synthetic",
                    "target": "https://app.test",
                    "script_code": "page.goto('https://app.test')",
                },
            ),
        )
    assert _result(response)["isError"] is True
    db.expire_all()
    made = (await db.scalars(select(Check).where(Check.agent_id == agent_id))).all()
    assert made == []
    row = await _last_call(db, "create_check")
    assert row is not None
    assert row.arguments["script_code"] == "<29 characters>"


SYNTHETIC_SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://app.test')\n"
    "    return {'status': 'success', 'steps': ['Loaded page']}\n"
)


def _synthetic_check(agent_id: UUID) -> dict[str, Any]:
    return {
        "agent_id": str(agent_id),
        "display_name": "browser",
        "check_type": "synthetic",
        "target": "https://app.test",
        "script_code": SYNTHETIC_SCRIPT,
    }


async def test_an_admin_read_write_token_cannot_create_a_synthetic_check(
    db: AsyncSession,
) -> None:
    """A synthetic check runs code on an agent: `checks:admin` on the token, too."""
    token = await _token(db, "admin", ["*:read", "*:write"])
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("create_check", _synthetic_check(agent_id)),
        )
    result = _result(response)
    assert result["isError"] is True
    assert "Synthetic checks require admin privileges" in result["content"][0]["text"]
    db.expire_all()
    made = (await db.scalars(select(Check).where(Check.agent_id == agent_id))).all()
    assert made == []


async def test_an_admin_read_write_token_cannot_rewrite_a_synthetic_script(
    db: AsyncSession,
) -> None:
    token = await _token(db, "admin", ["*:read", "*:write"])
    check = make_check(
        agent_id=await _agent(db),
        check_type="synthetic",
        target="https://app.test",
        script_code=SYNTHETIC_SCRIPT,
    )
    db.add(check)
    await db.flush()
    check_id = check.id
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "update_check",
                {
                    "check_id": str(check_id),
                    "changes": {
                        "script_code": SYNTHETIC_SCRIPT.replace("app.test", "b.test")
                    },
                },
            ),
        )
    assert _result(response)["isError"] is True
    db.expire_all()
    stored = await db.scalar(select(Check.script_code).where(Check.id == check_id))
    assert stored == SYNTHETIC_SCRIPT


@pytest.mark.parametrize(
    "scopes",
    [["*"], ["*:read", "*:write", "checks:admin"]],
    ids=["full", "read-write-and-checks-admin"],
)
async def test_an_admin_token_granting_checks_admin_creates_a_synthetic_check(
    db: AsyncSession, scopes: list[str]
) -> None:
    token = await _token(db, "admin", scopes)
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("create_check", _synthetic_check(agent_id)),
        )
    assert _payload(response)["check_type"] == "synthetic"


async def test_a_viewer_reads_a_check_s_credentials_masked(db: AsyncSession) -> None:
    token = await _token(db, "viewer", ["*:read"])
    agent_id = await _agent(db)
    check = make_check(
        agent_id=agent_id,
        check_type="http",
        target=f"https://monitor:{SECRET}@app.test/health",
    )
    db.add(check)
    await db.flush()
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("get_check", {"check_id": str(check.id)}),
        )
    assert _payload(response)["id"] == str(check.id)
    assert SECRET not in response.text


async def test_a_viewer_reads_a_query_and_a_description_masked(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db)
    query = f"SELECT * FROM dblink('host=h password={SECRET}', 'SELECT 1')"
    check = make_check(
        agent_id=agent_id,
        check_type="postgres",
        target="db.internal",
        check_config={"query": query},
        description=f"as monitor, password={SECRET}",
    )
    db.add(check)
    await db.flush()
    editor = await _token(db, "editor", ["*"])
    viewer = await _token(db, "viewer", ["*:read"])

    async with wire_client() as client:
        control = await client.post(
            "/mcp/",
            headers=_headers(editor),
            json=_call("get_check", {"check_id": str(check.id)}),
        )
        one = await client.post(
            "/mcp/",
            headers=_headers(viewer),
            json=_call("get_check", {"check_id": str(check.id)}),
        )
        page = await client.post(
            "/mcp/",
            headers=_headers(viewer),
            json=_call("list_checks", {"agent_id": str(agent_id)}),
        )

    assert _payload(control)["query"] == query
    assert _payload(one)["query"].startswith("SELECT * FROM dblink(")
    assert SECRET not in one.text
    assert SECRET not in page.text


async def test_a_viewer_reads_a_job_s_error_and_result_masked(
    db: AsyncSession,
) -> None:
    agent_id = await _agent(db)
    job = Job(
        id=uuid4(),
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent_id,
        params={"subnet": "192.168.7.0/24"},
        status=JobStatus.FAILED,
        priority=1,
        created_by="tester",
        error=f"connect to postgresql://monitor:{SECRET}@db.internal/app failed",
        result={
            "discovered_hosts": [{"ip": "192.168.7.11", "hostname": f"token={SECRET}"}]
        },
    )
    db.add(job)
    await db.flush()
    editor = await _token(db, "editor", ["*"])
    viewer = await _token(db, "viewer", ["*:read"])

    async with wire_client() as client:
        control = await client.post(
            "/mcp/",
            headers=_headers(editor),
            json=_call("get_job", {"job_id": str(job.id)}),
        )
        one = await client.post(
            "/mcp/",
            headers=_headers(viewer),
            json=_call("get_job", {"job_id": str(job.id)}),
        )
        page = await client.post(
            "/mcp/", headers=_headers(viewer), json=_call("list_jobs")
        )

    assert SECRET in control.text
    assert _payload(one)["id"] == str(job.id)
    assert [item["id"] for item in _payload(page)["items"]] == [str(job.id)]
    assert SECRET not in one.text
    assert SECRET not in page.text


async def test_the_audit_log_keeps_arguments_with_credentials_masked(
    db: AsyncSession,
) -> None:
    token = await _token(db, "editor", ["*"])
    agent_id = await _agent(db)
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call(
                "create_check",
                {
                    "agent_id": str(agent_id),
                    "display_name": "masked",
                    "check_type": "http",
                    "target": f"https://monitor:{SECRET}@app.test/health",
                },
            ),
        )
    assert _result(response)["isError"] is False
    row = await _last_call(db, "create_check")
    assert row is not None and row.success is True
    assert row.api_token_id is not None and row.user_id is not None
    assert SECRET not in json.dumps(row.arguments)
    assert row.arguments["display_name"] == "masked"


async def test_a_bad_argument_is_an_error_the_agent_can_correct(
    db: AsyncSession,
) -> None:
    token = await _token(db, "viewer", ["*:read"])
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("get_check", {"check_id": "not-a-uuid"}),
        )
    result = _result(response)
    assert result["isError"] is True
    assert "Invalid UUID for check_id" in result["content"][0]["text"]


async def test_an_unknown_id_is_the_core_s_not_found(db: AsyncSession) -> None:
    token = await _token(db, "viewer", ["*:read"])
    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("get_check", {"check_id": str(uuid4())}),
        )
    result = _result(response)
    assert result["isError"] is True
    assert "not found" in result["content"][0]["text"].lower()


# ── Maintenance jobs ────────────────────────────────────────────────────────


async def test_cancel_maintenance_job_cancels_a_queued_job_for_its_owner(
    db: AsyncSession,
) -> None:
    owner = make_user(role="editor")
    db.add(owner)
    await db.flush()
    _, owner_token = await ApiTokenCoreService.create_token(
        db, owner.id, ApiTokenCreate(name="mcp-owner", scopes=["*"])
    )
    queued, running = (
        MaintenanceJob(
            id=uuid4(),
            kind=MaintenanceJobKind.BULK_CHECK_DELETE,
            target_id=uuid4(),
            params={"check_ids": []},
            status=status,
            owner_id=owner.id,
        )
        for status in (MaintenanceJobStatus.QUEUED, MaintenanceJobStatus.RUNNING)
    )
    db.add_all([queued, running])
    await db.flush()
    queued_id, running_id = queued.id, running.id
    other = await _token(db, "editor", ["*"])

    async with wire_client() as client:
        refused = await client.post(
            "/mcp/",
            headers=_headers(other),
            json=_call("cancel_maintenance_job", {"job_id": str(queued_id)}),
        )
        started = await client.post(
            "/mcp/",
            headers=_headers(owner_token),
            json=_call("cancel_maintenance_job", {"job_id": str(running_id)}),
        )
        cancelled = await client.post(
            "/mcp/",
            headers=_headers(owner_token),
            json=_call("cancel_maintenance_job", {"job_id": str(queued_id)}),
        )

    assert _result(refused)["isError"] is True
    assert _result(started)["isError"] is True
    assert "already started" in _result(started)["content"][0]["text"]
    payload = _payload(cancelled)
    assert (payload["status"], payload["error"]) == (
        "failed",
        "Cancelled before it ran",
    )
    db.expire_all()
    stored = await db.scalars(
        select(MaintenanceJob.status).where(
            MaintenanceJob.id.in_([queued_id, running_id])
        )
    )
    assert sorted(stored) == ["failed", "running"]


async def test_cancel_maintenance_job_needs_an_editor_with_jobs_write(
    db: AsyncSession,
) -> None:
    assert "cancel_maintenance_job" in await _tool_names(
        await _token(db, "editor", ["jobs:write"])
    )
    assert "cancel_maintenance_job" not in await _tool_names(
        await _token(db, "editor", ["*:read"])
    )
    assert "cancel_maintenance_job" not in await _tool_names(
        await _token(db, "viewer", ["*"])
    )


async def _job_owned_by(db: AsyncSession, role: str, kind: MaintenanceJobKind) -> UUID:
    owner = make_user(role=role)
    db.add(owner)
    await db.flush()
    job = MaintenanceJob(
        id=uuid4(),
        kind=kind,
        target_id=uuid4(),
        params={"check_ids": []},
        status=MaintenanceJobStatus.QUEUED,
        owner_id=owner.id,
    )
    db.add(job)
    await db.flush()
    return job.id


async def _queued(db: AsyncSession, job_id: UUID) -> bool:
    db.expire_all()
    status = await db.scalar(
        select(MaintenanceJob.status).where(MaintenanceJob.id == job_id)
    )
    return status == MaintenanceJobStatus.QUEUED


@pytest.mark.parametrize(
    ("role", "scopes", "kind"),
    [
        # An admin's "Read and write" token: another admin's import, which it
        # could not have queued (import needs `checks:admin`).
        ("admin", ["*:read", "*:write"], MaintenanceJobKind.BULK_CHECK_IMPORT),
        # An editor: another user's agent delete.
        ("editor", ["*"], MaintenanceJobKind.AGENT_DELETE),
    ],
)
async def test_cancel_maintenance_job_refuses_another_users_job_without_checks_admin(
    db: AsyncSession, role: str, scopes: list[str], kind: MaintenanceJobKind
) -> None:
    job_id = await _job_owned_by(db, "admin", kind)
    token = await _token(db, role, scopes)

    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("cancel_maintenance_job", {"job_id": str(job_id)}),
        )

    assert _result(response)["isError"] is True
    assert await _queued(db, job_id)


async def test_cancel_maintenance_job_lets_an_admin_token_granting_checks_admin(
    db: AsyncSession,
) -> None:
    job_id = await _job_owned_by(db, "admin", MaintenanceJobKind.BULK_CHECK_IMPORT)
    token = await _token(db, "admin", ["*"])

    async with wire_client() as client:
        response = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_call("cancel_maintenance_job", {"job_id": str(job_id)}),
        )

    assert _payload(response)["status"] == "failed"
    assert not await _queued(db, job_id)


async def test_cancel_maintenance_job_calls_are_audited_refused_and_done(
    db: AsyncSession,
) -> None:
    owner = make_user(role="editor")
    other = make_user(role="editor")
    db.add_all([owner, other])
    await db.flush()
    owner_id, other_id = owner.id, other.id
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_DELETE,
        target_id=uuid4(),
        params={"check_ids": []},
        status=MaintenanceJobStatus.QUEUED,
        owner_id=owner_id,
    )
    db.add(job)
    await db.flush()
    job_id = job.id
    _, owner_token = await ApiTokenCoreService.create_token(
        db, owner_id, ApiTokenCreate(name="o", scopes=["*"])
    )
    _, other_token = await ApiTokenCoreService.create_token(
        db, other_id, ApiTokenCreate(name="x", scopes=["*"])
    )

    async with wire_client() as client:
        for token in (other_token, owner_token):
            await client.post(
                "/mcp/",
                headers=_headers(token),
                json=_call("cancel_maintenance_job", {"job_id": str(job_id)}),
            )

    db.expire_all()
    rows = (
        await db.scalars(
            select(MCPToolCall).where(MCPToolCall.tool_name == "cancel_maintenance_job")
        )
    ).all()
    by_user = {row.user_id: row for row in rows}
    assert by_user[other_id].success is False
    assert by_user[owner_id].success is True
    assert str(job_id) in json.dumps(by_user[owner_id].arguments)
    assert not await _queued(db, job_id)
