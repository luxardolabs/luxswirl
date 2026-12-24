"""The delete confirmation counts the agent's checks that other agents run now:
they are deleted with it, so they stop there too."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.models.agent_model import Agent
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SELECTOR = {"tags": ["web"]}


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c


async def _agents(db: AsyncSession, **sibling: Any) -> tuple[Agent, Agent]:
    doomed = make_agent(tags=["web"])
    other = make_agent(**{"tags": ["web"], **sibling})
    db.add_all([doomed, other])
    await db.flush()
    return doomed, other


async def _shown(db: AsyncSession, web: AsyncClient, agent: Agent) -> tuple[int, str]:
    count = await AgentAssignmentCoreService.count_owned_run_elsewhere(db, agent.id)
    page = await web.get(f"/agents/{agent.id}/delete-impact")
    assert page.status_code == 200, page.text
    return count, " ".join(page.text.split())


async def test_a_replicate_check_a_live_sibling_runs_is_told(
    db: AsyncSession, web: AsyncClient
) -> None:
    doomed, _ = await _agents(db)
    db.add(
        make_check(
            agent_id=doomed.id, assignment_mode="replicate", agent_selector=SELECTOR
        )
    )
    await db.flush()
    count, page = await _shown(db, web, doomed)
    assert count == 1
    assert "<strong>1</strong> of these checks also runs on other agents" in page
    assert "stops there too" in page


async def test_a_distribute_check_is_told_only_while_another_agent_runs_it(
    db: AsyncSession, web: AsyncClient
) -> None:
    doomed, other = await _agents(db)
    check = make_check(
        agent_id=doomed.id, assignment_mode="distribute", agent_selector=SELECTOR
    )
    db.add(check)
    await db.flush()
    away = utc_now() - timedelta(days=1)
    for silent, count in ((doomed, 1), (other, 0)):
        doomed.last_seen = other.last_seen = utc_now()
        silent.last_seen = away
        await db.flush()
        running = await AgentAssignmentCoreService.agents_running(db, check)
        assert running == [(other if count else doomed).id]
        shown, page = await _shown(db, web, doomed)
        assert shown == count
        assert ("stops there too" in page) is bool(count)


@pytest.mark.parametrize(
    ("check", "sibling"),
    [
        (
            {"assignment_mode": "replicate", "agent_selector": SELECTOR},
            {"tags": ["db"]},
        ),
        (
            {"assignment_mode": "replicate", "agent_selector": SELECTOR},
            {"approval_status": "disabled"},
        ),
        (
            {
                "assignment_mode": "replicate",
                "agent_selector": SELECTOR,
                "enabled": False,
            },
            {},
        ),
        ({"agent_selector": SELECTOR}, {}),
    ],
    ids=["no-other-agent", "sibling-disabled", "check-disabled", "plain"],
)
async def test_a_check_no_other_agent_runs_is_not_mentioned(
    db: AsyncSession, web: AsyncClient, check: dict[str, Any], sibling: dict[str, Any]
) -> None:
    doomed, _ = await _agents(db, **sibling)
    db.add(make_check(agent_id=doomed.id, **check))
    await db.flush()
    count, page = await _shown(db, web, doomed)
    assert count == 0
    assert "other agents" not in page
    assert "1 check" in page


async def test_the_count_reads_no_more_for_more_checks(db: AsyncSession) -> None:
    doomed, _ = await _agents(db)
    connection = (await db.connection()).sync_connection
    seen: list[str] = []

    def note(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    taken = []
    for total in (1, 20):
        db.add_all(
            make_check(
                agent_id=doomed.id, assignment_mode="replicate", agent_selector=SELECTOR
            )
            for _ in range(total)
        )
        await db.flush()
        seen.clear()
        event.listen(connection, "before_cursor_execute", note)
        await AgentAssignmentCoreService.count_owned_run_elsewhere(db, doomed.id)
        event.remove(connection, "before_cursor_execute", note)
        taken.append(len(seen))
    assert taken[0] == taken[1] <= 3


async def test_the_mcp_tool_says_so(db: AsyncSession) -> None:
    _, token = await make_mcp_token(db, "editor", ["*"])
    async with mcp_client(token) as mcp:
        said = (await mcp.tools())["delete_agent"]["description"]
    assert "other agents" in said
