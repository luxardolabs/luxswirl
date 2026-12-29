"""A form held open by a slow body past its session writes nothing, on each route that
makes or changes what is watched: alerts, checks, jobs and an agent's own settings.

The routes read their forms in different places (the framework before the sign-in
check, the route or its view service after it), so each is held open here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.session_crud import SessionCRUD
from app.main import app
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.job_model import Job
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

pytestmark = pytest.mark.integration

FORM = {"Content-Type": "application/x-www-form-urlencoded"}
ROUTES = ["alerts.create", "checks.create", "jobs.create", "agents.update"]


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


class _Site:
    """An editor, an agent with one check, and what the forms of each route made."""

    def __init__(self, worker_db: Any) -> None:
        self._db = worker_db
        self.user = self.agent = self.check = UUID(int=0)

    async def fill(self) -> None:
        async with self._db() as s:
            user = make_user(username=f"held-{uuid4().hex[:8]}", role="editor")
            agent = make_agent()
            s.add_all([user, agent])
            await s.flush()
            check = make_check(agent_id=agent.id)
            s.add(check)
            await s.commit()
            self.user, self.agent, self.check = user.id, agent.id, check.id

    async def signed_in(self) -> AsyncClient:
        async with self._db() as s:
            _, token = await AuthCoreService().create_session(s, self.user)
            await s.commit()
        return AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://test",
            cookies={settings.security.session_cookie_name: token},
        )

    async def end_sessions(self) -> None:
        async with self._db() as s:
            await SessionCRUD.delete_active_for_user(s, self.user)
            await s.commit()

    def request(self, route: str, name: str) -> tuple[str, str, dict[str, str]]:
        """The method, address and form that write `name` through `route`."""
        agent = str(self.agent)
        if route == "agents.update":
            address = app.url_path_for(route, agent_id=agent)
            return "PATCH", address, {"agent_name": name}
        forms = {
            "alerts.create": {
                "name": name,
                "trigger_type": "status_change",
                "trigger_consecutive_failures": "3",
                "is_enabled": "true",
                f"check_{self.check}": str(self.check),
            },
            "checks.create": {
                "agent_id": agent,
                "check_type": "ping",
                "display_name": name,
                "target": "93.184.216.34",
                "timeout_seconds": "5",
            },
            "jobs.create": {"job_type": "network_discover", "agent_id": agent},
        }
        return "POST", app.url_path_for(route), forms[route]

    async def written(self, route: str, name: str) -> int:
        counted = {
            "alerts.create": select(func.count(Alert.id)).where(Alert.name == name),
            "checks.create": select(func.count(Check.id)).where(
                Check.display_name == name
            ),
            "jobs.create": select(func.count(Job.id)),
            "agents.update": select(func.count(Agent.id)).where(
                Agent.agent_name == name
            ),
        }
        async with self._db() as s:
            return await s.scalar(counted[route]) or 0


async def _held(
    client: AsyncClient,
    request: tuple[str, str, dict[str, str]],
    meanwhile: Callable[[], Awaitable[None]],
    **headers: str,
) -> Response:
    """Send the form, its last bytes once `meanwhile` has run."""
    method, address, form = request
    body = urlencode(form).encode()

    async def slowly() -> AsyncIterator[bytes]:
        yield body[:5]
        await meanwhile()
        yield body[5:]

    return await client.request(
        method, address, content=slowly(), headers={**FORM, **headers}
    )


@pytest.mark.parametrize("route", ROUTES)
async def test_a_form_held_open_past_its_session_writes_nothing(
    worker_db: Any, route: str
) -> None:
    site = _Site(worker_db)
    await site.fill()

    async with await site.signed_in() as client:
        page = await _held(client, site.request(route, "held"), site.end_sessions)
    async with await site.signed_in() as client:
        fragment = await _held(
            client,
            site.request(route, "held"),
            site.end_sessions,
            **{"HX-Request": "true"},
        )

    login = app.url_path_for("auth.login_page")
    assert await site.written(route, "held") == 0
    assert page.status_code == 303, page.text
    assert page.headers["location"].startswith(login)
    assert fragment.status_code == 204, fragment.text
    assert fragment.headers["HX-Redirect"].startswith(login)


@pytest.mark.parametrize("route", ROUTES)
async def test_the_same_form_held_open_in_its_session_is_written(
    worker_db: Any, route: str
) -> None:
    site = _Site(worker_db)
    await site.fill()

    async def nothing() -> None:
        return None

    async with await site.signed_in() as client:
        answer = await _held(client, site.request(route, "kept"), nothing)

    assert answer.status_code == 200, answer.text
    assert await site.written(route, "kept") == 1
