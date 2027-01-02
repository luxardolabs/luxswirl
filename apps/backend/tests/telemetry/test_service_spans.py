"""A span in every service method: a step of the trace it is called in, and none outside.

That each method has one is the guard's to say (`obs.method_span`). What is here is what
such a span does, and the routes of the nine ways a signed-in user is named, of which the
guard reads one.
"""

from __future__ import annotations

import inspect
from typing import Any, get_type_hints
from uuid import uuid4

import pytest
from _route_table import iter_routes
from app.core.exceptions import AgentNotFoundException, ValidationException
from app.core.telemetry import create_service_span, spanned
from app.main import app
from app.schemas.api_token_schema import ApiPrincipal
from app.schemas.auth_schema import CurrentUserDTO
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.scheduler_core_service import SchedulerCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from fastapi.routing import APIRoute
from fixtures.collector import Collector
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.integration
async def test_what_a_worker_looks_for_each_second_is_no_trace(
    db: AsyncSession, collector: Collector
) -> None:
    await AlertDecisionCoreService.checks_released(db)
    assert collector.spans == []


@pytest.mark.integration
async def test_in_a_request_it_is_a_step_that_says_what_it_was_asked_about(
    db: AsyncSession, collector: Collector
) -> None:
    missing = uuid4()
    with (
        create_service_span("Request", "get", root=True),
        pytest.raises(AgentNotFoundException),
    ):
        await AgentCoreService.get_agent(db, missing)
    request = collector.span("Request.get")
    step = collector.span("AgentCoreService.get_agent")
    assert (step.trace_id, step.parent_id) == (request.trace_id, request.span_id)
    assert step.attributes["agent_id"] == str(missing)
    assert step.failed
    assert step.attributes["error.type"] == "AgentNotFoundException"


@pytest.mark.integration
async def test_an_error_a_method_answers_for_is_on_its_span_by_type_alone(
    db: AsyncSession, collector: Collector
) -> None:
    missing = uuid4()
    with (
        create_service_span("Request", "put", root=True),
        pytest.raises(ValidationException, match=str(missing)),
    ):
        await StatusPageCoreService.require_agents(db, [missing])
    step = collector.span("StatusPageCoreService.require_agents")
    assert step.failed
    assert b"No agent has the id" not in collector.everything


@pytest.mark.unit
async def test_an_id_that_is_no_id_stays_here(collector: Collector) -> None:
    class Service:
        @staticmethod
        @spanned(ids=("check_id", "agent_id"))
        async def look(check_id: object, agent_id: object = None) -> None:
            """Nothing."""

    with create_service_span("Request", "get", root=True):
        await Service.look("the payroll server")
    assert collector.span("Service.look").attributes == {
        "service.name": "Service",
        "code.function.name": "Service.look",
    }


@pytest.mark.unit
async def test_a_pass_of_the_scheduler_that_fails_waits_longer_for_the_next(
    monkeypatch: pytest.MonkeyPatch, collector: Collector
) -> None:
    scheduler = SchedulerCoreService()
    waited: list[float] = []

    async def fails() -> None:
        if not waited:
            raise RuntimeError

    async def wait(seconds: float) -> None:
        waited.append(seconds)
        vars(scheduler)["_running"] = len(waited) < 2

    monkeypatch.setattr(scheduler, "_process_due_jobs", fails)
    monkeypatch.setattr("app.services.core.scheduler_core_service.asyncio.sleep", wait)
    vars(scheduler)["_running"] = True
    await scheduler._scheduler_loop()
    assert waited == [30, 10]
    assert collector.spans == []


@pytest.mark.unit
def test_every_route_of_a_signed_in_user_says_so_on_its_span() -> None:
    def names_a_user(hint: Any) -> bool:
        return any(
            who in (hint, *getattr(hint, "__args__", ()))
            for who in (CurrentUserDTO, ApiPrincipal)
        )

    signed_in = {
        route.endpoint
        for route, _ in iter_routes(app.routes)
        if isinstance(route, APIRoute)
        for name, hint in get_type_hints(route.endpoint).items()
        if name != "return" and not name.startswith("_") and names_a_user(hint)
    }
    assert len(signed_in) > 300
    silent = [
        f"{endpoint.__module__}.{endpoint.__name__}"
        for endpoint in signed_in
        if "enrich_span_from_user" not in inspect.unwrap(endpoint).__code__.co_names
    ]
    assert silent == []
