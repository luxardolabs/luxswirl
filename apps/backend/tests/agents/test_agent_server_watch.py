"""An agent that watches the server is told in its heartbeat's answer when the server
could tell nobody of an outage, and is shown with how its own messages go."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from agents.test_agent_clock_behind_migration import _column
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.background import alerting_word_worker
from app.core import alerting_word
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alive_call_core_service import AliveCallCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.web_client import web_client_as
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SENT = {
    "way": "email",
    "last_tried_at": "2026-12-31T06:17:00+00:00",
    "last_sent_at": "2026-12-31T06:17:00+00:00",
    "error": None,
}
WATCH = {"test_every_days": 7, "ways": [SENT]}
REFUSED = SENT | {
    "way": "webhook",
    "last_sent_at": None,
    "error": "the webhook answered HTTP 404",
}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    """The word's own clock, a while after the server started."""
    now = [1000.0]
    monkeypatch.setattr(alerting_word, "monotonic", lambda: now[0])
    alerting_word.start()
    now[0] += 600
    yield now
    alerting_word.forget()


type Beating = tuple[AsyncClient, UUID, dict[str, str]]


@pytest_asyncio.fixture
async def beating(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Beating]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    row = make_agent(approval_status="pending", agent_name="store")
    db.add(row)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, row.id, actor_is_admin=True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        yield client, row.id, {"Authorization": f"Bearer {key}"}


async def _beat(beating: Beating, **said: Any) -> dict[str, Any]:
    client, agent_id, headers = beating
    answer = await client.post(
        "/api/v1/agent/heartbeat",
        json={"agent_id": str(agent_id), "timestamp": utc_now().isoformat(), **said},
        headers=headers,
    )
    assert answer.status_code == 200, answer.text
    body: dict[str, Any] = api_body(answer)
    return body


async def _stored(db: AsyncSession, agent_id: UUID) -> Agent:
    row = await db.scalar(
        select(Agent)
        .where(Agent.id == agent_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


# ── What the server says of itself ───────────────────────────────────────────


async def test_an_agent_that_watches_is_told_why_nobody_would_be(
    beating: Beating, clock: list[float]
) -> None:
    alerting_word.note(["alerts are not being decided"])
    told = await _beat(beating, server_watch=WATCH)
    assert told["cannot_alert"] == ["alerts are not being decided"]
    alerting_word.note([])
    assert (await _beat(beating, server_watch=WATCH))["cannot_alert"] == []
    # Any other agent, an older one among them, is told nothing.
    assert (await _beat(beating))["cannot_alert"] is None


def test_what_was_not_worked_out_lately_is_a_reason(clock: list[float]) -> None:
    alerting_word.note([])
    clock[0] += 119
    assert alerting_word.cannot_alert() == []
    clock[0] += 2
    assert alerting_word.cannot_alert() == [alerting_word.UNKNOWN]


def test_a_server_that_has_just_started_says_nothing_bad_of_itself(
    clock: list[float],
) -> None:
    alerting_word.start()
    assert alerting_word.cannot_alert() is None
    alerting_word.note(["the pass for silent checks and agents did not run"])
    assert alerting_word.cannot_alert() is None
    alerting_word.note([])
    assert alerting_word.cannot_alert() == []
    alerting_word.note(["no"])
    clock[0] += 120
    assert alerting_word.cannot_alert() == ["no"]


async def test_the_word_costs_a_heartbeat_no_statement(
    beating: Beating, clock: list[float]
) -> None:
    alerting_word.note(["no"])
    ran: list[str] = []

    def note(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        ran.append(statement)

    await _beat(beating, server_watch=WATCH)
    event.listen(Engine, "before_cursor_execute", note)
    try:
        await _beat(beating)
        without, ran[:] = len(ran), []
        await _beat(beating, server_watch=WATCH)
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    # The column itself goes with the one update of the row.
    assert len(ran) == without > 0


async def test_the_loop_works_it_out_and_a_database_that_hangs_makes_it_old(
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    said = await _worked_out_once()
    # Nothing runs in the suite: no pass, and no alert.
    assert any("no alert that is on" in reason for reason in said or [])

    async def hangs(_db: AsyncSession, _now: Any) -> list[str]:
        await asyncio.sleep(30)
        return []

    monkeypatch.setattr(AliveCallCoreService, "why_not", hangs)
    monkeypatch.setattr(alerting_word_worker, "ROUND_SECONDS", 0.05)
    with pytest.raises(TimeoutError):
        await alerting_word_worker.work_out()
    clock[0] += 121
    assert alerting_word.cannot_alert() == [alerting_word.UNKNOWN]


async def _worked_out_once() -> list[str] | None:
    await alerting_word_worker.work_out()
    return alerting_word.cannot_alert()


# ── What the agent says of its watch ─────────────────────────────────────────


@pytest.mark.parametrize(
    "said",
    [
        "yes",
        {"ways": "email"},
        {"ways": [{"way": "email", "last_sent_at": "soon"}]},
        {"ways": [{"way": "e\u0000mail"}]},
        {"ways": [SENT] * 11},
        [],
    ],
)
async def test_a_watch_that_cannot_be_read_costs_no_heartbeat(
    db: AsyncSession, beating: Beating, said: Any
) -> None:
    await _beat(beating, server_watch=said)
    assert (await _stored(db, beating[1])).server_watch is None


async def test_the_last_word_is_kept_and_an_agent_that_stops_watching_says_so(
    db: AsyncSession, beating: Beating
) -> None:
    long = SENT | {"error": "x" * 5000}
    await _beat(beating, server_watch=WATCH | {"ways": [long]})
    kept = (await _stored(db, beating[1])).server_watch
    assert kept is not None and len(kept["ways"][0]["error"]) == 200
    await _beat(beating)
    assert (await _stored(db, beating[1])).server_watch is None


async def test_it_is_shown_on_the_card_and_the_alerting_page_and_to_an_assistant(
    db: AsyncSession, beating: Beating
) -> None:
    async with web_client_as(db, "viewer") as web:
        page = await web.get("/alerting")
        assert "None: no agent tells you itself" in page.text

        untried = {"way": "email", "last_tried_at": None, "last_sent_at": None}
        await _beat(beating, server_watch=WATCH | {"ways": [untried]})
        assert "watches LuxSwirl: not tried yet" in (await web.get("/agents")).text
        page = await web.get("/alerting")
        assert "No email message sent yet" in page.text

        await _beat(beating, server_watch=WATCH)
        card = await web.get("/agents")
        assert "watches LuxSwirl</span>" in _tight(card.text)
        page = await web.get("/alerting")
        assert "Last email message sent" in page.text

        await _beat(beating, server_watch=WATCH | {"ways": [SENT, REFUSED]})
        card = await web.get("/agents")
        assert "watches LuxSwirl: message not sent" in card.text
        page = await web.get("/alerting")
        assert (
            "The last webhook message was not sent: the webhook answered" in page.text
        )

    _, token = await user_with_token(db, "viewer", ["*"])
    async with mcp_http() as http:
        viewer = McpCaller(http, token)
        agent = await viewer.ok("get_agent", agent_id=str(beating[1]))
        health = await viewer.ok("alerting_health")
    assert agent["server_watch"]["ways"][1]["error"] == "the webhook answered HTTP 404"
    [watching] = health["watching_agents"]
    assert (watching["agent_name"], watching["is_online"]) == ("store", True)
    assert (
        "The agent store watches LuxSwirl, and its last webhook message was not sent: "
        "the webhook answered HTTP 404"
    ) in health["needs_a_look"]


async def test_a_watch_with_nobody_online_needs_a_look(
    db: AsyncSession, beating: Beating
) -> None:
    await _beat(beating, server_watch=WATCH)
    said = "No agent that watches LuxSwirl is online: store"
    _, token = await user_with_token(db, "viewer", ["*"])
    async with mcp_http() as http:
        viewer = McpCaller(http, token)
        assert said not in (await viewer.ok("alerting_health"))["needs_a_look"]
        await _beat(beating, server_watch=WATCH, status="offline", is_shutdown=True)
        assert said in (await viewer.ok("alerting_health"))["needs_a_look"]


def _tight(page: str) -> str:
    return " ".join(page.split()).replace(" <", "<").replace("> ", ">")


# ── The migration ────────────────────────────────────────────────────────────

_REVISION = (
    Path(__file__).resolve().parent.parent.parent
    / "alembic"
    / "versions"
    / "056_agent_server_watch.py"
)


def _run(connection: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev056", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, step)()


async def test_the_column_goes_and_comes_back(db: AsyncSession) -> None:
    db.add(make_agent(server_watch=WATCH))
    await db.flush()
    await db.run_sync(lambda s: _run(s.connection(), "downgrade"))
    assert await _column(db, "agents", "server_watch") is None
    await db.run_sync(lambda s: _run(s.connection(), "upgrade"))
    assert await _column(db, "agents", "server_watch") == (
        "json",
        False,
        Agent.__table__.c.server_watch.comment,
    )
    assert (await db.execute(text("SELECT server_watch FROM agents"))).one() == (None,)
