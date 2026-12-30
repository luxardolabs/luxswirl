"""Prompts and resources: what a client lists for its person, and may attach.

Each is offered and answered under the token's role and scopes, as the tools it stands
on are, spends the token's budget and is audited as a tool call is.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from app.core import rate_limit
from app.mcp.authorization import PROMPT_TOOLS, REGISTRY, RESOURCE_TOOLS
from app.mcp.prompts import ALL_PROMPTS, WRITERS
from app.mcp.resources import RESOURCES, TEMPLATES
from app.models.enum_model import MCPDenialCode
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.status_page_model import StatusPage
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from limits import RateLimitItemPerMinute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

READS = ["checks:read", "agents:read", "alerts:read", "notifications:read"]
PROMPTS = {"triage_outage", "morning_report", "why_was_nobody_told"}
NO_ONES = "0199aaaa-0000-7000-8000-000000000001"
FORBIDDEN, BAD_ARGUMENT, NOT_FOUND = -32600, -32602, -32002


# ── Registered, by construction ──────────────────────────────────────────────


@pytest.mark.unit
def test_every_prompt_and_resource_is_registered() -> None:
    names = {prompt.name for prompt in ALL_PROMPTS}
    assert names == set(PROMPT_TOOLS) == set(WRITERS)
    assert set(RESOURCES) | set(TEMPLATES) == set(RESOURCE_TOOLS)
    needed = {
        t for tools in (*PROMPT_TOOLS.values(), *RESOURCE_TOOLS.values()) for t in tools
    }
    assert needed <= set(REGISTRY)


@pytest.mark.unit
def test_a_prompt_names_only_tools_it_is_gated_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool a prompt sends the assistant to, and the token may not call, would be a
    dead end the gate never saw."""
    monkeypatch.setattr("app.mcp.prompts.get_base_url", lambda: "https://t")
    takes = {p.name: {a.name for a in p.arguments or ()} for p in ALL_PROMPTS}
    for name, write in WRITERS.items():
        text = write({"check": "shop"} if "check" in takes[name] else {})
        named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text))
        assert named & set(REGISTRY) == set(PROMPT_TOOLS[name]), name


# ── Over the wire ────────────────────────────────────────────────────────────


@asynccontextmanager
async def _caller(
    db: AsyncSession, role: str, scopes: list[str]
) -> AsyncIterator[McpCaller]:
    _, token = await user_with_token(db, role, scopes)
    async with mcp_http() as http:
        yield McpCaller(http, token)


async def _names(caller: McpCaller) -> tuple[set[str], set[str], set[str]]:
    prompts = (await caller.rpc("prompts/list"))["prompts"]
    resources = (await caller.rpc("resources/list"))["resources"]
    templates = (await caller.rpc("resources/templates/list"))["resourceTemplates"]
    return (
        {p["name"] for p in prompts},
        {r["uri"] for r in resources},
        {t["uriTemplate"] for t in templates},
    )


async def _error(
    caller: McpCaller, method: str, params: dict[str, Any]
) -> tuple[int, str]:
    response = await caller.send(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )
    error = api_body(response)["error"]
    return error["code"], error["message"]


async def _audited(db: AsyncSession) -> list[tuple[str, bool, Any]]:
    """By name: a test's calls are in one transaction, and so of one moment."""
    rows = await db.scalars(select(MCPToolCall).order_by(MCPToolCall.tool_name))
    return [(row.tool_name, row.success, row.denial_code) for row in rows]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("role", "scopes", "prompts", "resources"),
    [
        ("viewer", ["*:read"], PROMPTS, {"fleet_health", "check", "status_page"}),
        (
            "editor",
            ["*:read", "*:write"],
            {*PROMPTS, "set_up_email_alerts"},
            {"fleet_health", "check", "status_page"},
        ),
        # The role alone, or the scope alone, is not enough.
        ("viewer", ["*"], PROMPTS, {"fleet_health", "check", "status_page"}),
        ("admin", ["checks:read"], set(), {"check"}),
        ("admin", ["status_pages:read"], set(), {"status_page"}),
        ("admin", ["users:read"], set(), set()),
    ],
)
async def test_a_token_is_offered_what_it_may_use(
    db: AsyncSession,
    role: str,
    scopes: list[str],
    prompts: set[str],
    resources: set[str],
) -> None:
    addresses = {str(r.uri) for n, r in RESOURCES.items() if n in resources}
    templates = {t.uriTemplate for n, t in TEMPLATES.items() if n in resources}

    async with _caller(db, role, scopes) as caller:
        assert await _names(caller) == (prompts, addresses, templates)


@pytest.mark.integration
async def test_a_prompt_is_written_for_what_the_person_gave(db: AsyncSession) -> None:
    async with _caller(db, "viewer", READS) as caller:
        triage = await caller.rpc(
            "prompts/get", {"name": "triage_outage", "arguments": {"check": "shop web"}}
        )
        report = await caller.rpc(
            "prompts/get", {"name": "morning_report", "arguments": {"hours": "12"}}
        )

    [message] = triage["messages"]
    text = message["content"]["text"]
    assert message["role"] == "user"
    assert '"shop web"' in text
    # The order an operator asks in.
    order = [text.index(t) for t in ("fleet_health", "what_happened", "explain_alerts")]
    assert order == sorted(order)
    assert "last 12 hours" in report["messages"][0]["content"]["text"]
    assert await _audited(db) == [
        ("prompt:morning_report", True, None),
        ("prompt:triage_outage", True, None),
    ]
    asked = await db.scalar(
        select(MCPToolCall.arguments).where(
            MCPToolCall.tool_name == "prompt:triage_outage"
        )
    )
    assert asked == {"check": "shop web"}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("name", "arguments", "code", "says"),
    [
        ("morning_report", {"hours": "0"}, BAD_ARGUMENT, "whole number from 1"),
        ("morning_report", {"hours": "soon"}, BAD_ARGUMENT, "whole number from 1"),
        ("triage_outage", {"check": "a\nb"}, BAD_ARGUMENT, "check"),
        ("triage_outage", {"check": "a" * 256}, BAD_ARGUMENT, "at most 255"),
        ("triage_outage", {"chekc": "a"}, BAD_ARGUMENT, "triage_outage takes: check"),
        ("no_such_prompt", {}, FORBIDDEN, "Unknown prompt: no_such_prompt"),
        ("fleet_health", {}, FORBIDDEN, "Unknown prompt: fleet_health"),
        ("set_up_email_alerts", {}, FORBIDDEN, "requires the editor role"),
    ],
)
async def test_a_prompt_that_cannot_be_given_is_refused_and_audited(
    db: AsyncSession, name: str, arguments: dict[str, str], code: int, says: str
) -> None:
    async with _caller(db, "viewer", ["*"]) as caller:
        got, message = await _error(
            caller, "prompts/get", {"name": name, "arguments": arguments}
        )

    assert got == code, message
    assert says in message
    [(audited, success, denial)] = await _audited(db)
    assert (audited, success) == (f"prompt:{name}", False)
    assert (denial is not None) == (code == FORBIDDEN)


@pytest.mark.integration
async def test_a_resource_is_what_its_tool_answers(db: AsyncSession) -> None:
    """The same document, so a viewer reads the target as they do anywhere."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, target="https://user:hunter2@example.com/a/secret-path"
    )
    page = StatusPage(slug="shop", name="Shop")
    db.add_all([check, page])
    await db.flush()

    async with _caller(db, "viewer", ["*:read"]) as caller:
        for uri, tool, arguments in (
            ("luxswirl://fleet-health", "fleet_health", {}),
            (f"luxswirl://checks/{check.id}", "get_check", {"check_id": str(check.id)}),
            (
                f"luxswirl://status-pages/{page.id}",
                "get_status_page",
                {"status_page_id": str(page.id)},
            ),
        ):
            [content] = (await caller.rpc("resources/read", {"uri": uri}))["contents"]
            assert (content["uri"], content["mimeType"]) == (uri, "application/json")
            read = json.loads(content["text"])
            told = await caller.ok(tool, **arguments)
            assert read.keys() == told.keys()
            if tool == "get_check":
                assert read["target"] == told["target"] == "https://example.com"
                assert "hunter2" not in content["text"]

    rows = await _audited(db)
    assert [name for name, _, _ in rows] == [
        "fleet_health",
        "get_check",
        "get_status_page",
        "resource:check",
        "resource:fleet_health",
        "resource:status_page",
    ]
    assert all(success for _, success, _ in rows)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("scopes", "uri", "code", "says", "audited"),
    [
        (["*"], f"luxswirl://checks/{NO_ONES}", NOT_FOUND, "not found", "check"),
        (["*"], "luxswirl://checks/not-an-id", BAD_ARGUMENT, "Invalid UUID", "check"),
        (["*"], "luxswirl://users/1", FORBIDDEN, "Unknown resource", "unknown"),
        (["*"], "file:///etc/passwd", FORBIDDEN, "Unknown resource", "unknown"),
        (["*"], f"luxswirl://checks/{NO_ONES}/x", FORBIDDEN, "Unknown", "unknown"),
        (
            ["status_pages:read"],
            f"luxswirl://checks/{NO_ONES}",
            FORBIDDEN,
            "requires scope checks:read",
            "check",
        ),
        (
            ["checks:read"],
            "luxswirl://fleet-health",
            FORBIDDEN,
            "requires scope agents:read",
            "fleet_health",
        ),
    ],
)
async def test_a_resource_that_cannot_be_read_is_refused_and_audited(
    db: AsyncSession, scopes: list[str], uri: str, code: int, says: str, audited: str
) -> None:
    async with _caller(db, "admin", scopes) as caller:
        got, message = await _error(caller, "resources/read", {"uri": uri})

    assert got == code, message
    assert says in message
    [(name, success, denial)] = await _audited(db)
    assert (name, success) == (f"resource:{audited}", False)
    assert (denial is not None) == (code == FORBIDDEN)


@pytest.mark.integration
async def test_an_address_of_no_resource_is_audited_by_its_size(
    db: AsyncSession,
) -> None:
    async with _caller(db, "viewer", ["*"]) as caller:
        await _error(
            caller, "resources/read", {"uri": "https://u:hunter2@example.com/token"}
        )

    row = (await db.scalars(select(MCPToolCall))).one()
    assert row.denial_code == MCPDenialCode.UNKNOWN_TOOL
    assert "hunter2" not in json.dumps(
        [row.arguments, row.error_message, row.tool_name]
    )
    assert set(row.arguments) == {"uri"}


@pytest.mark.integration
async def test_an_unexpected_failure_keeps_its_text_to_itself(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(arguments: dict[str, str]) -> str:
        raise RuntimeError("SELECT secret FROM users")

    monkeypatch.setitem(WRITERS, "morning_report", broken)
    async with _caller(db, "viewer", ["*"]) as caller:
        code, message = await _error(caller, "prompts/get", {"name": "morning_report"})

    assert code == -32603
    assert "SELECT" not in message


@pytest.mark.integration
async def test_prompts_and_resources_spend_the_tokens_budget(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rate_limit.mcp_token_calls, "limits", (RateLimitItemPerMinute(3),)
    )
    async with _caller(db, "viewer", ["*"]) as caller:
        await caller.rpc("prompts/list")
        await caller.rpc("prompts/get", {"name": "morning_report"})
        await caller.rpc("resources/read", {"uri": "luxswirl://fleet-health"})
        over = await caller.send(
            {"jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {}}
        )

    assert over.status_code == 429
