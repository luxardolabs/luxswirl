"""The limits an input is held to are the input's: a check stored before a limit
existed is still served, listed and exported, while an import refuses such a value."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.import_export_schema import CheckExport
from app.services.core.agent_core_service import AgentCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from fixtures.mcp_client import make_mcp_token, mcp_client
from pydantic import ValidationError

LONG = "h" * 600


@pytest_asyncio.fixture
async def http(worker_db) -> AsyncIterator[httpx.AsyncClient]:
    limiter.reset()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    ) as c:
        yield c
    limiter.reset()


async def _agent_with_key(maker) -> tuple[UUID, dict[str, str]]:
    async with maker() as s:
        agent = make_agent(approval_status="pending")
        s.add(agent)
        await s.flush()
        _, key = await AgentCoreService.approve_agent(s, agent.id, actor_is_admin=True)
        await s.commit()
        return agent.id, {"Authorization": f"Bearer {key}"}


async def _store(maker, agent_id: UUID, **fields: Any) -> None:
    async with maker() as s:
        s.add(make_check(agent_id=agent_id, **fields))
        await s.commit()


async def _token(maker) -> str:
    async with maker() as s:
        _, token = await make_mcp_token(s, "admin", ["*"])
        await s.commit()
    return token


@pytest.mark.integration
@pytest.mark.parametrize("target", ["h" * 500, LONG], ids=["control", "over"])
async def test_a_long_stored_target_is_served_and_listed(
    worker_db, http, target: str
) -> None:
    agent_id, key = await _agent_with_key(worker_db)
    await _store(worker_db, agent_id, target=target)
    served = await http.get(
        "/api/v1/agent/checks", params={"agent_id": str(agent_id)}, headers=key
    )
    assert served.status_code == 200, served.text[:200]
    assert [c["target"] for c in api_body(served)["checks"]] == [target]
    listed = await http.get(
        "/api/v1/admin/checks",
        headers={"Authorization": f"Bearer {await _token(worker_db)}"},
    )
    assert listed.status_code == 200, listed.text[:200]


DEEP: dict[str, Any] = {}
for _ in range(150):
    DEEP = {"a": DEEP}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("stored", "field", "exported"),
    [
        ({"tags": ["fine"]}, "tags", ["fine"]),
        ({"tags": ["a" * 101]}, "tags", ["a" * 101]),
        ({"tags": ["two\nlines"]}, "tags", ["two\nlines"]),
        ({"tags": ["t"] * 101}, "tags", ["t"] * 101),
        ({"target": LONG}, "target", LONG),
        (
            {"check_type": "postgres", "check_config": {"query": "a\x00b"}},
            "query",
            "a\x00b",
        ),
        (
            {"check_type": "http", "check_config": {"accepted_statuses": ["9xx"]}},
            "accepted_statuses",
            ["9xx"],
        ),
        (
            {"assignment_mode": "replicate", "agent_selector": DEEP},
            "agent_selector",
            DEEP,
        ),
        (
            {"assignment_mode": "replicate", "agent_selector": {"tags": 5}},
            "agent_selector",
            {"tags": 5},
        ),
    ],
    ids=[
        "control",
        "long-tag",
        "tag-of-two-lines",
        "too-many-tags",
        "long-target",
        "nul-in-query",
        "unknown-status",
        "deep-selector",
        "unreadable-selector",
    ],
)
@pytest.mark.parametrize("surface", ["api", "mcp"])
async def test_one_old_value_does_not_stop_the_agents_export(
    worker_db, http, surface: str, stored: dict[str, Any], field: str, exported: Any
) -> None:
    agent_id, _ = await _agent_with_key(worker_db)
    await _store(worker_db, agent_id, **stored)
    token = await _token(worker_db)
    if surface == "mcp":
        async with mcp_client(token) as mcp:
            document = await mcp.call("export_checks", {"agent_id": str(agent_id)})
    else:
        got = await http.get(
            f"/api/v1/admin/agents/{agent_id}/checks/export",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert got.status_code == 200, got.text[:200]
        document = api_body(got)
    (entry,) = document["checks"]
    assert entry[field] == exported


@pytest.mark.parametrize(
    "fields",
    [
        {"tags": ["a" * 101]},
        {"tags": ["two\nlines"]},
        {"tags": ["t"] * 101},
        {"query": "a\x00b"},
        {"accepted_statuses": ["9xx"]},
        {"assignment_mode": "replicate", "agent_selector": DEEP},
    ],
    ids=["long-tag", "two-lines", "too-many", "nul", "status", "deep"],
)
def test_an_import_still_refuses_it(fields: dict[str, Any]) -> None:
    entry = {"name": "n", "check_type": "ping", "target": "h", **fields}
    with pytest.raises(ValidationError):
        CheckExport.model_validate(entry)
