"""The server marks the 404 that means "no such agent", and no other.

The agent registers again only on a 404 marked `X-LuxSwirl-Refused:
agent-unknown` (`app.shared.agent_protocol`): one without the mark is a
proxy's, a wrong route's, or names something other than the agent (a job, a
check), and the agent keeps its credentials. So every agent route that reads
the agent a request names marks its 404 for an agent with no row, and no other
404 carries the mark. Each agent route is probed with an agent the server does
not know, and the probes must cover every route there is.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from _route_table import iter_routes
from app.core.agent_refusals import AgentProtocolRoute
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    CheckNotFoundException,
    NotFoundException,
)
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER, REFUSED
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fixtures.envelope import api_body
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

AGENT_PREFIX = "/api/v1/agent"


def _agent_routes() -> set[tuple[str, str]]:
    return {
        (method, path)
        for route, path in iter_routes(app.routes)
        if path.startswith(AGENT_PREFIX)
        for method in getattr(route, "methods", None) or ()
    }


@pytest_asyncio.fixture(params=[True, False], ids=["auth-on", "auth-off"])
async def client(
    db: AsyncSession, monkeypatch, request: pytest.FixtureRequest
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", request.param)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _approved_agent(client: AsyncClient, db: AsyncSession) -> tuple[UUID, str]:
    _, registration_key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="agent-unknown"), created_by="tests"
    )
    resp = await client.post(
        f"{AGENT_PREFIX}/register",
        json={"hostname": "unknown.test"},
        headers={"Authorization": f"Bearer {registration_key}"},
    )
    assert resp.status_code == 201, resp.text
    agent_id = UUID(api_body(resp)["agent_id"])
    _, key = await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)
    return agent_id, key


def _artifact(agent_id: UUID) -> dict[str, object]:
    return {
        "agent_id": str(agent_id),
        "check_id": str(uuid4()),
        "check_result_id": str(uuid4()),
        "check_result_timestamp": utc_now().isoformat(),
        "artifact_type": "screenshot",
        "content_type": "image/png",
        "filename": "shot.png",
        "data_base64": base64.b64encode(b"png").decode(),
    }


async def test_each_agent_route_marks_only_its_agent_unknown_404(
    client: AsyncClient, db: AsyncSession
) -> None:
    known, key = await _approved_agent(client, db)
    unknown = uuid4()
    own_key = {"Authorization": f"Bearer {key}"}
    probes: dict[tuple[str, str], Response] = {}

    async def probe(method: str, template: str, path: str, **kwargs) -> None:
        limiter.reset()
        probes[(method, template)] = await client.request(method, path, **kwargs)

    await probe(
        "POST",
        f"{AGENT_PREFIX}/register",
        f"{AGENT_PREFIX}/register",
        json={"hostname": "x"},
        headers={"Authorization": "Bearer luxswirl_rk_wrong"},
    )
    await probe(
        "POST",
        f"{AGENT_PREFIX}/heartbeat",
        f"{AGENT_PREFIX}/heartbeat",
        json={
            "agent_id": str(unknown),
            "timestamp": utc_now().isoformat(),
            "status": "online",
        },
        headers=own_key,
    )
    await probe(
        "POST",
        f"{AGENT_PREFIX}/{{agent_id}}/recover-key",
        f"{AGENT_PREFIX}/{unknown}/recover-key",
        headers={"Authorization": "Bearer luxswirl_rk_wrong"},
    )
    await probe(
        "GET",
        f"{AGENT_PREFIX}/checks",
        f"{AGENT_PREFIX}/checks",
        params={"agent_id": str(unknown)},
        headers=own_key,
    )
    await probe(
        "POST",
        f"{AGENT_PREFIX}/reports",
        f"{AGENT_PREFIX}/reports",
        json={"agent_id": str(unknown), "checks": []},
        headers=own_key,
    )
    # A job the server does not know: a 404 about the job, not the agent.
    await probe(
        "POST",
        f"{AGENT_PREFIX}/jobs/{{job_id}}/start",
        f"{AGENT_PREFIX}/jobs/{uuid4()}/start",
        headers=own_key,
    )
    await probe(
        "POST",
        f"{AGENT_PREFIX}/jobs/{{job_id}}/results",
        f"{AGENT_PREFIX}/jobs/{uuid4()}/results",
        json={"status": "completed"},
        headers=own_key,
    )
    await probe(
        "POST",
        f"{AGENT_PREFIX}/artifacts",
        f"{AGENT_PREFIX}/artifacts",
        json=_artifact(unknown),
        headers=own_key,
    )

    await probe(
        "POST",
        f"{AGENT_PREFIX}/check-runs/claim",
        f"{AGENT_PREFIX}/check-runs/claim",
        params={"agent_id": str(unknown)},
        headers=own_key,
    )
    # A check run the server does not know: a 404 about the run.
    await probe(
        "POST",
        f"{AGENT_PREFIX}/check-runs/{{run_id}}/result",
        f"{AGENT_PREFIX}/check-runs/{uuid4()}/result",
        json={"result": {}},
        headers=own_key,
    )

    # A new agent route needs a probe here too.
    assert set(probes) == _agent_routes()
    agent_unknown = {
        ("POST", f"{AGENT_PREFIX}/heartbeat"),
        ("GET", f"{AGENT_PREFIX}/checks"),
        ("POST", f"{AGENT_PREFIX}/reports"),
        ("POST", f"{AGENT_PREFIX}/artifacts"),
        ("POST", f"{AGENT_PREFIX}/check-runs/claim"),
    }
    for route, resp in probes.items():
        if route in agent_unknown:
            assert resp.status_code == 404, (route, resp.status_code, resp.text)
            assert resp.headers.get(REFUSAL_HEADER) == AGENT_UNKNOWN, (
                f"{route} sent an unmarked agent-unknown 404"
            )
        else:
            assert resp.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN, (
                f"{route} marked {resp.status_code} as agent-unknown"
            )

    # The known agent's own artifact for a check the server does not know:
    # a 404 (or a refusal) about the check, never agent-unknown.
    limiter.reset()
    no_check = await client.post(
        f"{AGENT_PREFIX}/artifacts", json=_artifact(known), headers=own_key
    )
    assert no_check.status_code in (403, 404), no_check.text
    assert no_check.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN


async def test_a_route_that_matches_nothing_is_not_marked(
    client: AsyncClient,
) -> None:
    resp = await client.get(f"{AGENT_PREFIX}/no-such-route")

    assert resp.status_code == 404
    assert resp.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN


async def test_only_an_agent_not_found_raised_in_a_route_is_marked() -> None:
    """Core can find the agent gone after the route's dependency read it (a
    delete landing between them): that AgentNotFoundException is marked; any
    other 404 a route raises is not."""
    router = APIRouter(route_class=AgentProtocolRoute)

    @router.get("/agent-gone")
    async def agent_gone() -> None:
        raise AgentNotFoundException(str(uuid4()))

    @router.get("/check-gone")
    async def check_gone() -> None:
        raise CheckNotFoundException(str(uuid4()), "web")

    @router.get("/http-404")
    async def http_404() -> None:
        raise HTTPException(404, "Job not found")

    probe_app = FastAPI()
    probe_app.include_router(router)

    @probe_app.exception_handler(AgentNotFoundException)
    @probe_app.exception_handler(CheckNotFoundException)
    async def _render(_request: Request, exc: NotFoundException) -> JSONResponse:
        # The app's handler, reduced: the error rendered with its headers.
        return JSONResponse({"error": exc.error_code}, 404, headers=exc.headers)

    async with AsyncClient(
        transport=ASGITransport(app=probe_app), base_url="http://test"
    ) as c:
        agent_gone_resp = await c.get("/agent-gone")
        check_gone_resp = await c.get("/check-gone")
        http_resp = await c.get("/http-404")

    assert agent_gone_resp.headers.get(REFUSAL_HEADER) == AGENT_UNKNOWN
    assert REFUSAL_HEADER not in check_gone_resp.headers
    assert REFUSAL_HEADER not in http_resp.headers


async def test_a_disabled_agent_is_refused_never_unknown(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Disable keeps an agent out without deleting it: its heartbeat and its
    check list are refused 403, marked, never the agent-unknown 404 an agent
    registers again on, so it neither registers again nor runs a check."""
    agent_id, key = await _approved_agent(client, db)
    await AgentCoreService.disable_agent(db, agent_id, reason="tests")
    own_key = {"Authorization": f"Bearer {key}"}

    limiter.reset()
    beat = await client.post(
        f"{AGENT_PREFIX}/heartbeat",
        json={
            "agent_id": str(agent_id),
            "timestamp": utc_now().isoformat(),
            "status": "online",
        },
        headers=own_key,
    )
    limiter.reset()
    checks = await client.get(
        f"{AGENT_PREFIX}/checks", params={"agent_id": str(agent_id)}, headers=own_key
    )

    if not settings.security.auth_enabled:
        # Authentication off judges no key and no status: nothing is refused.
        assert beat.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN
        assert checks.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN
        return
    assert beat.status_code == 403, beat.text
    assert beat.headers.get(REFUSAL_HEADER) == REFUSED
    assert checks.status_code == 403, checks.text
    assert checks.headers.get(REFUSAL_HEADER) == REFUSED
