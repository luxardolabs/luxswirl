"""What the suite's own judge of the four agent routes that may answer busy lets pass."""

from __future__ import annotations

import json

import pytest
from app.core.agent_refusals import AgentRefusalMarkMiddleware
from fixtures.agent_busy_alone import BUSY_ROUTES, other_server_errors
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

pytestmark = pytest.mark.unit

BUSY = json.dumps({"error": "AGENT_BUSY", "message": "Send it again."})


async def _seen(path: str, status: int, body: str) -> list[str]:
    async def answer(_: Request) -> Response:
        if status == 0:
            raise ZeroDivisionError
        return PlainTextResponse(body, status_code=status)

    served = Starlette(
        routes=[Route(path, answer)],
        middleware=[Middleware(AgentRefusalMarkMiddleware)],
    )
    transport = ASGITransport(app=served, raise_app_exceptions=False)
    with other_server_errors() as found:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await client.get(path)
    return found


@pytest.mark.parametrize("path", sorted(BUSY_ROUTES))
@pytest.mark.parametrize(
    ("status", "body", "passes"),
    [
        (200, "{}", True),
        (503, BUSY, True),
        (503, json.dumps({"error": "SERVICE_UNAVAILABLE"}), False),
        (503, "no JSON", False),
        (500, BUSY, False),
        (502, "", False),
        # Answered by no handler.
        (0, "", False),
    ],
)
async def test_the_busy_answer_alone_passes(
    path: str, status: int, body: str, passes: bool
) -> None:
    assert (await _seen(path, status, body) == []) is passes


def test_each_route_it_judges_is_one_the_suite_leaves_out(
    pytestconfig: pytest.Config,
) -> None:
    left_out = [
        plugin.EXPECT_5XX
        for plugin in pytestconfig.pluginmanager.get_plugins()
        if hasattr(plugin, "EXPECT_5XX")
    ]
    assert len(left_out) == 1
    assert left_out[0] >= BUSY_ROUTES
