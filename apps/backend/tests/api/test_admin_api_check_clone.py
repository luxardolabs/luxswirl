"""A clone of a check on the admin API and over MCP: the scope its alerts need, and
the refusal of a source no check could be made from now."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.check_config import UNSET_RUNS_AS
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.enum_model import MCPDenialCode
from app.models.mcp_tool_call_model import MCPToolCall
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
CHECKS_ONLY = ["checks:read", "checks:write"]
WITH_ALERTS = [*CHECKS_ONLY, "alerts:write"]


@pytest_asyncio.fixture
async def http(worker_db) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client
    limiter.reset()


async def _source(
    maker, *alerts: tuple[dict[str, Any], dict[str, Any]], **fields: Any
) -> UUID:
    """A stored check, and an alert paired with it for each (alert, pair) given."""
    agent = make_agent()
    check = make_check(agent_id=agent.id, **fields)
    check_id = check.id
    async with maker() as s:
        s.add(agent)
        await s.flush()
        s.add(check)
        await s.flush()
        for alert_fields, pair_fields in alerts:
            alert = make_alert(**alert_fields)
            s.add(alert)
            await s.flush()
            s.add(
                make_alert_check_mapping(
                    alert_id=alert.id, check_id=check_id, **pair_fields
                )
            )
        await s.commit()
    return check_id


async def _token(maker, scopes: list[str]) -> str:
    async with maker() as s:
        _, token = await make_mcp_token(s, "editor", scopes)
        await s.commit()
    return token


async def _clone_by_api(http: AsyncClient, token: str, check_id: UUID):
    return await http.post(
        f"{CHECKS}/{check_id}/clone",
        json={"display_name": "copy"},
        headers={"Authorization": f"Bearer {token}"},
    )


def _asked(check_id: UUID) -> dict[str, Any]:
    return {"check_id": str(check_id), "changes": {"display_name": "copy"}}


async def _counts(maker) -> tuple[int, int]:
    """How many checks, and how many alert pairs, are stored."""
    async with maker() as s:
        checks = await s.scalar(select(func.count()).select_from(Check))
        pairs = await s.scalar(select(func.count()).select_from(AlertCheckMapping))
    return checks or 0, pairs or 0


# Pairs a copy takes: an alert's own, and a global one's switched off for the check.
COPIED: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "assigned": ({}, {}),
    "global switched off": ({"is_global": True}, {"is_enabled": False}),
}


@pytest.mark.parametrize("pair", COPIED)
async def test_a_clone_that_copies_alerts_needs_alerts_write(
    worker_db, http: AsyncClient, pair: str
) -> None:
    source = await _source(worker_db, COPIED[pair])

    refused = await _clone_by_api(http, await _token(worker_db, CHECKS_ONLY), source)

    assert refused.status_code == 403, refused.text
    assert "alerts:write" in api_body(refused)["message"]
    assert await _counts(worker_db) == (1, 1)
    done = await _clone_by_api(http, await _token(worker_db, WITH_ALERTS), source)
    assert done.status_code == 201, done.text
    assert await _counts(worker_db) == (2, 2)


async def test_a_clone_over_mcp_that_copies_alerts_needs_alerts_write(
    worker_db,
) -> None:
    source = await _source(worker_db, COPIED["assigned"])

    async with mcp_client(await _token(worker_db, CHECKS_ONLY)) as mcp:
        said = await mcp.refused("clone_check", _asked(source))

    assert said.startswith("FORBIDDEN")
    assert "alerts:write" in said
    assert await _counts(worker_db) == (1, 1)
    async with worker_db() as s:
        call = (await s.scalars(select(MCPToolCall))).one()
        assert (call.success, call.denial_code) == (
            False,
            MCPDenialCode.SCOPE_INSUFFICIENT,
        )
    async with mcp_client(await _token(worker_db, WITH_ALERTS)) as mcp:
        await mcp.call("clone_check", _asked(source))
    assert await _counts(worker_db) == (2, 2)


@pytest.mark.parametrize(
    "alerts",
    [[], [({"is_global": True}, {})]],
    ids=["no alert", "global with nothing of its own"],
)
async def test_a_clone_with_no_alert_to_copy_needs_no_more_than_checks(
    worker_db, http: AsyncClient, alerts: list[tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    source = await _source(worker_db, *alerts)

    done = await _clone_by_api(http, await _token(worker_db, CHECKS_ONLY), source)

    assert done.status_code == 201, done.text
    assert await _counts(worker_db) == (2, len(alerts))


# ── a source stored before a limit ───────────────────────────────────────────

PAST_A_LIMIT = {
    "tags": {"tags": ["a" * 101]},
    "target": {"target": "h" * 600},
    "agent_selector": {
        "assignment_mode": "replicate",
        "agent_selector": {"tags": 5},
    },
}


@pytest.mark.parametrize("field", PAST_A_LIMIT)
async def test_a_source_past_a_limit_is_refused_by_the_fields_name(
    worker_db, http: AsyncClient, field: str
) -> None:
    source = await _source(worker_db, **PAST_A_LIMIT[field])
    token = await _token(worker_db, CHECKS_ONLY)

    by_api = await _clone_by_api(http, token, source)
    async with mcp_client(token) as mcp:
        by_mcp = await mcp.refused("clone_check", _asked(source))

    assert by_api.status_code == 422, by_api.text
    message = api_body(by_api)["message"]
    assert message.startswith(field), message
    assert by_mcp == f"Error: {message}"


@pytest.mark.parametrize("write", ["create", "change", "clone"])
async def test_a_blocked_address_is_refused_as_any_invalid_value_is(
    worker_db, http: AsyncClient, write: str
) -> None:
    source = await _source(worker_db, check_type="http", target="https://192.0.2.10/")
    headers = {"Authorization": f"Bearer {await _token(worker_db, CHECKS_ONLY)}"}
    async with worker_db() as s:
        agent_id = (await s.get_one(Check, source)).agent_id
    blocked = {"target": "http://169.254.169.254/latest/", "display_name": "copy"}

    if write == "create":
        body = {**blocked, "agent_id": str(agent_id), "check_type": "http"}
        answer = await http.post(CHECKS, json=body, headers=headers)
    elif write == "change":
        answer = await http.patch(f"{CHECKS}/{source}", json=blocked, headers=headers)
    else:
        answer = await http.post(
            f"{CHECKS}/{source}/clone", json=blocked, headers=headers
        )

    assert answer.status_code == 422, answer.text
    assert "169.254.169.254" in api_body(answer)["message"]


async def test_a_clone_of_a_check_with_no_timeout_runs_as_it_does(
    http: AsyncClient, worker_db
) -> None:
    source = await _source(worker_db, timeout_seconds=None)
    async with worker_db() as s:
        _, token = await make_mcp_token(s, "editor", CHECKS_ONLY)
        await s.commit()

    made = await http.post(
        f"{CHECKS}/{source}/clone",
        json={"display_name": "copy"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert made.status_code == 201, made.text
    assert api_body(made)["timeout_seconds"] == UNSET_RUNS_AS["timeout_seconds"]
