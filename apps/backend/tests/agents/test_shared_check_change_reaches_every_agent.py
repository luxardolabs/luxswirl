"""A change to a shared check reaches every agent that runs it at its next heartbeat.

A replicate check runs on agents that do not own it, and a distribute check may run
on one that does not. The version a heartbeat answers with (`config_version`) moves
for each of them, by whichever path the check is written, and stays put otherwise.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.schemas.check_schema import CheckUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
TAGS = {"tags": ["edge"]}


class Scene:
    """Two agents that can run one shared check, a parent for it, and a way in."""

    def __init__(self, maker, http: AsyncClient, token: str, ids: list[UUID]) -> None:
        self.maker = maker
        self.http = http
        self.token = token
        self.owner, self.other, self.outside, self.check, self.parent = ids

    async def api(self, method: str, path: str, body: dict[str, Any]) -> None:
        answer = await self.http.request(
            method,
            f"{CHECKS}{path}",
            json=body,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        assert answer.is_success, answer.text[:300]

    async def core(self, write: Callable[[Any], Awaitable[Any]]) -> Any:
        async with self.maker() as s:
            done = await write(s)
            await s.commit()
            return done

    async def told(self) -> dict[UUID, str]:
        """What each agent that runs the check is answered at a heartbeat."""
        async with self.maker() as s:
            versions = {}
            for agent_id in (self.owner, self.other):
                agent = await s.get(Agent, agent_id)
                assert agent is not None
                runs = await AgentAssignmentCoreService.get_checks_for_agent(s, agent)
                if self.check in {check.id for check in runs}:
                    versions[
                        agent_id
                    ] = await AgentAssignmentCoreService.config_version(s, agent)
            return versions


@pytest_asyncio.fixture
async def http(worker_db) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client
    limiter.reset()


async def _scene(maker, http: AsyncClient, mode: str) -> Scene:
    owner, other = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    outside = make_agent()
    if mode == "distribute":
        # Only the other agent is in the pool, so the owner never runs it.
        owner.tags = []
    parent = make_check(agent_id=outside.id)
    check = make_check(
        agent_id=owner.id,
        display_name="shared",
        check_type="http",
        target="https://192.0.2.10/old",
        assignment_mode=mode,
        agent_selector=TAGS,
    )
    ids = [owner.id, other.id, outside.id, check.id, parent.id]
    async with maker() as s:
        s.add_all([owner, other, outside])
        await s.flush()
        s.add_all([parent, check])
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        _, token = await make_mcp_token(s, "admin", ["*"])
        _, session = await AuthCoreService().create_session(s, user.id)
        await s.commit()
    http.cookies.set(settings.security.session_cookie_name, session)
    return Scene(maker, http, token, ids)


async def _edit(scene: Scene) -> None:
    await scene.api("PATCH", f"/{scene.check}", {"target": "https://192.0.2.10/new"})


async def _disable(scene: Scene) -> None:
    await scene.api("POST", f"/{scene.check}/disable", {})


async def _bulk_disable(scene: Scene) -> None:
    await scene.api("POST", "/bulk/disable", {"check_ids": [str(scene.check)]})


async def _bulk_modify(scene: Scene) -> None:
    done = await scene.core(
        lambda s: CheckCoreService.bulk_modify(
            s, [scene.check], CheckUpdate(interval_seconds=77), actor_is_admin=True
        )
    )
    assert done["success_count"] == 1, done


async def _move(scene: Scene) -> None:
    done = await scene.core(
        lambda s: CheckCoreService.bulk_modify(
            s, [scene.check], CheckUpdate(), scene.outside, actor_is_admin=True
        )
    )
    assert done["success_count"] == 1, done


async def _import_replace(scene: Scene) -> None:
    entry = {
        "name": "shared",
        "check_type": "http",
        "target": "https://192.0.2.10/imported",
    }
    done = await scene.core(
        lambda s: CheckTransferCoreService.bulk_import_checks(
            s, scene.owner, [entry], True, actor_is_admin=True
        )
    )
    assert done["updated"] == 1, done


async def _dependents(scene: Scene) -> None:
    done = await scene.core(
        lambda s: CheckDependencyCoreService.set_dependents(
            s, scene.parent, [scene.check], actor_is_admin=True
        )
    )
    assert done == (1, 0)


async def _web_toggle(scene: Scene) -> None:
    answer = await scene.http.post(
        f"/checks/{scene.check}/toggle",
        headers={"HX-Request": "true", "Origin": str(scene.http.base_url)},
    )
    assert answer.status_code == 200, answer.text[:300]


async def _mcp_disable(scene: Scene) -> None:
    async with mcp_client(scene.token) as mcp:
        await mcp.call("disable_check", {"check_id": str(scene.check)})


WRITES = {
    "edit": _edit,
    "disable": _disable,
    "bulk disable": _bulk_disable,
    "bulk modify": _bulk_modify,
    "move": _move,
    "import with replace": _import_replace,
    "dependents": _dependents,
    "web toggle": _web_toggle,
    "mcp disable": _mcp_disable,
}


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize("write", WRITES)
async def test_every_agent_that_runs_the_check_is_told(
    worker_db, http: AsyncClient, write: str, mode: str
) -> None:
    scene = await _scene(worker_db, http, mode)
    before = await scene.told()
    ran_by = {scene.owner, scene.other} if mode == "replicate" else {scene.other}
    assert before.keys() == ran_by
    assert await scene.told() == before  # unchanged while nothing is written

    await WRITES[write](scene)

    after = await scene.told()
    assert after.keys() == ran_by
    kept = [agent_id for agent_id in ran_by if after[agent_id] == before[agent_id]]
    assert kept == [], "not told: it runs the old check until its sync interval"


async def test_a_check_the_agent_does_not_run_changes_nothing_for_it(
    worker_db, http: AsyncClient
) -> None:
    scene = await _scene(worker_db, http, "replicate")
    before = await scene.told()
    await scene.api("PATCH", f"/{scene.parent}", {"interval_seconds": 77})
    assert await scene.told() == before


async def test_the_version_costs_no_statement_beyond_the_check_list(
    worker_db, http: AsyncClient
) -> None:
    scene = await _scene(worker_db, http, "replicate")

    async def statements(read: Callable[[Any, Agent], Awaitable[Any]]) -> list[str]:
        seen: list[str] = []

        def note(_conn, _cursor, statement: str, *_rest: object) -> None:
            seen.append(statement)

        async with worker_db() as s:
            agent = await s.get(Agent, scene.other)
            connection = (await s.connection()).sync_connection
            event.listen(connection, "before_cursor_execute", note)
            await read(s, agent)
            event.remove(connection, "before_cursor_execute", note)
        return seen

    listed = await statements(AgentAssignmentCoreService.get_checks_for_agent)
    assert listed
    assert await statements(AgentAssignmentCoreService.config_version) == listed
