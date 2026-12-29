"""A write that waited for a row its request needs is kept only while what let the
request in still holds, whichever surface asked and wherever the write waits.

Some writes reach the database as their service makes them, some (a row deleted through
the session) only as the transaction ends, and some are made in a transaction of their
own, beside the request's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.crud.alert_crud import AlertCRUD
from app.main import app
from app.models.api_token_model import ApiToken
from app.models.enum_model import SchedulerJobCategory, SchedulerTriggerType
from app.models.job_model import Job
from app.models.scheduler_model import JobConfiguration
from app.models.session_model import Session
from app.services.core.auth_core_service import AuthCoreService
from fixtures.ended_sign_in import signed_in_client, waits_for_a_lock
from fixtures.factories import (
    make_agent,
    make_alert,
    make_notification_provider,
    make_user,
)
from fixtures.mcp_wire import McpCaller, mcp_http, token_for
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, text, update

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


@dataclass(frozen=True)
class _World:
    """An admin signed in on every surface, and one row of each kind written to."""

    me: UUID
    cookie: str
    token: str
    ids: dict[str, str]


@dataclass(frozen=True)
class _Act:
    """One write: the row it waits on, the call of it on each surface (its route's
    name and method, its tool), and what shows it was made."""

    table: str
    web: tuple[str, str]
    api: tuple[str, str]
    tool: str
    made: str


_GONE = "select deleted_at is not null from {table} where id::text = :id"
_NO_ROW = "select count(*) = 0 from {table} where id::text = :id"

ACTS = {
    "alert deleted": _Act(
        "alerts",
        ("DELETE", "alerts.delete"),
        ("DELETE", "api.admin.alerts.delete"),
        "delete_alert",
        _GONE,
    ),
    "platform alert deleted": _Act(
        "alerts",
        ("DELETE", "alerting.platform_alerts.delete"),
        ("DELETE", "api.admin.platform_alerts.delete"),
        "delete_platform_alert",
        _GONE,
    ),
    "provider deleted": _Act(
        "notification_providers",
        ("DELETE", "notification_providers.delete"),
        ("DELETE", "api.admin.notification_providers.delete"),
        "delete_notification_provider",
        _GONE,
    ),
    "agent job deleted": _Act(
        "jobs",
        ("DELETE", "jobs.delete"),
        ("DELETE", "api.admin.jobs.delete"),
        "delete_job",
        _NO_ROW,
    ),
    "scheduled job turned off": _Act(
        "job_configurations",
        ("POST", "scheduler_jobs.toggle"),
        ("POST", "api.admin.scheduler_jobs.disable"),
        "disable_scheduler_job",
        "select not enabled from {table} where job_key = :id",
    ),
    "scheduled job reset": _Act(
        "job_configurations",
        ("POST", "scheduler_jobs.reset"),
        ("POST", "api.admin.scheduler_jobs.reset"),
        "reset_scheduler_job",
        "select retry_count = 0 from {table} where job_key = :id",
    ),
    "scheduled job run": _Act(
        "job_configurations",
        ("POST", "scheduler_jobs.run"),
        ("POST", "api.admin.scheduler_jobs.run"),
        "run_scheduler_job",
        "select count(*) > 0 from job_executions where job_key = :id",
    ),
}
# The argument each act's row is named by: in a route's path, and in a tool's call.
_NAMED = {
    "alert deleted": ("alert_id", "alert_id"),
    "platform alert deleted": ("alert_id", "alert_id"),
    "provider deleted": ("provider_id", "provider_id"),
    "agent job deleted": ("job_id", "job_id"),
}


async def _world(worker_db: Any) -> _World:
    async with worker_db() as s:
        # A second admin, so none of this is about the last one.
        me, spare = (
            make_user(username=f"adm-{uuid4().hex[:6]}", role="admin") for _ in "12"
        )
        alert = make_alert()
        platform = make_alert(trigger_type="platform_health", trigger_config={})
        provider = make_notification_provider()
        agent = make_agent()
        scheduled = JobConfiguration(
            job_key=f"job_{uuid4().hex[:8]}",
            function_name="nothing",
            display_name="J",
            category=SchedulerJobCategory.SYSTEM,
            trigger_type=SchedulerTriggerType.INTERVAL,
            interval_seconds=3600,
            enabled=True,
            retry_count=2,
        )
        s.add_all([me, spare, alert, platform, provider, agent, scheduled])
        await s.flush()
        job = Job(
            job_type="network_scan", status="pending", priority=0, agent_id=agent.id
        )
        s.add(job)
        _, cookie = await AuthCoreService().create_session(s, me.id)
        token = await token_for(s, me.id, ["*"])
        await s.commit()
        return _World(
            me=me.id,
            cookie=cookie,
            token=token,
            ids={
                "alert deleted": str(alert.id),
                "platform alert deleted": str(platform.id),
                "provider deleted": str(provider.id),
                "agent job deleted": str(job.id),
                "scheduled job turned off": scheduled.job_key,
                "scheduled job reset": scheduled.job_key,
                "scheduled job run": scheduled.job_key,
            },
        )


async def _send(surface: str, name: str, world: _World) -> tuple[bool, str]:
    """Make the write; whether it was answered as refused, and the answer."""
    act, target = ACTS[name], world.ids[name]
    in_path, in_call = _NAMED.get(name, ("job_key", "job"))
    if surface == "mcp":
        async with mcp_http() as http:
            return await McpCaller(http, world.token).call(
                act.tool, **{in_call: target}
            )
    method, route = act.web if surface == "web" else act.api
    client = (
        signed_in_client(world.cookie)
        if surface == "web"
        else AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://test",
            headers={"Authorization": f"Bearer {world.token}"},
        )
    )
    async with client:
        answer = await client.request(
            method, app.url_path_for(route, **{in_path: target})
        )
    signed_out = 303 if surface == "web" else 401
    return (
        answer.status_code == signed_out,
        f"{answer.status_code} {answer.text[:300]}",
    )


async def _end_sign_in(worker_db: Any, surface: str, world: _World) -> None:
    async with worker_db() as s:
        if surface == "web":
            await s.execute(delete(Session).where(Session.user_id == world.me))
        else:
            await s.execute(
                update(ApiToken)
                .where(ApiToken.user_id == world.me)
                .values(revoked_at=func.now())
            )
        await s.commit()


@pytest.mark.parametrize("ends", [False, True], ids=["live", "ended"])
@pytest.mark.parametrize("act", ACTS)
@pytest.mark.parametrize("surface", ["web", "api", "mcp"])
async def test_a_write_that_waited_past_its_sign_in_is_not_made(
    worker_db: Any, surface: str, act: str, ends: bool
) -> None:
    world = await _world(worker_db)
    named = {"id": world.ids[act]}
    table = ACTS[act].table
    column = "job_key" if table == "job_configurations" else "id::text"

    async with worker_db() as holder:
        await holder.execute(
            text(f"select 1 from {table} where {column} = :id for update"), named
        )
        call = asyncio.create_task(_send(surface, act, world))
        await waits_for_a_lock(worker_db)
        if ends:
            # What let the request in is held by nobody while the request waits.
            async with asyncio.timeout(10):
                await _end_sign_in(worker_db, surface, world)
        await holder.commit()
        refused, said = await call

    async with worker_db() as s:
        made = await s.scalar(text(ACTS[act].made.format(table=table)), named)
    assert (made, refused) == (not ends, ends), said


async def test_a_run_refused_for_its_sign_in_leaves_the_job_free(
    worker_db: Any,
) -> None:
    """The scheduler, or the next admin, runs it without waiting for a lease to end."""
    world = await _world(worker_db)
    key = world.ids["scheduled job run"]
    async with worker_db() as holder:
        await holder.execute(
            text("select 1 from job_configurations where job_key = :id for update"),
            {"id": key},
        )
        call = asyncio.create_task(_send("web", "scheduled job run", world))
        await waits_for_a_lock(worker_db)
        await _end_sign_in(worker_db, "web", world)
        await holder.commit()
        await call

    failed, said = await _send("mcp", "scheduled job run", world)

    assert not failed, said


@pytest.mark.parametrize(
    "second", ["alerts.delete", "alerts.toggle"], ids=["delete", "toggle"]
)
async def test_two_tabs_of_one_session_do_not_deadlock(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """One tab has switched an alert off, and not committed, as the other deletes it (or
    switches it back)."""
    world = await _world(worker_db)
    alert = world.ids["alert deleted"]
    written, go = asyncio.Event(), asyncio.Event()
    save: Callable[..., Any] = AlertCRUD.save_alert

    async def held_save(db: Any, alert: Any) -> Any:
        saved = await save(db, alert)
        written.set()
        await go.wait()
        return saved

    monkeypatch.setattr(AlertCRUD, "save_alert", staticmethod(held_save))
    method = "DELETE" if second == "alerts.delete" else "POST"

    async with (
        signed_in_client(world.cookie) as one,
        signed_in_client(world.cookie) as other,
    ):
        toggle = asyncio.create_task(
            one.post(app.url_path_for("alerts.toggle", alert_id=alert))
        )
        await asyncio.wait_for(written.wait(), 10)
        then = asyncio.create_task(
            other.request(method, app.url_path_for(second, alert_id=alert))
        )
        await waits_for_a_lock(worker_db)
        go.set()
        answers = [(await toggle).status_code, (await then).status_code]

    assert max(answers) < 400, answers
