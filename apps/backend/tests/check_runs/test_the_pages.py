"""The check form's Test button and the check panel's Run now, and what they show."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.check_run_model import CheckRun
from app.services.core.check_run_core_service import NOT_ANSWERED
from fixtures.check_runs import FAILED, PASSED, add_agent, answer, api, orders
from fixtures.factories import make_check
from fixtures.web_client import web_client_as
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _form(agent_id: UUID, **fields: Any) -> dict[str, Any]:
    """What the create form posts, no name given yet."""
    return {
        "agent_id": str(agent_id),
        "check_type": "http",
        "display_name": "",
        "target": "https://example.com/health",
        "interval": "60",
        "timeout_seconds": "9",
        "expected_status": "200",
        "http_method": "GET",
        **fields,
    }


async def test_the_form_tries_what_it_holds(db: AsyncSession) -> None:
    agent = await add_agent(db)
    async with web_client_as(db, "editor") as web, api() as client:
        page = await web.get("/checks/create-form")
        assert 'hx-post="/checks/test"' in page.text

        asked = await web.post("/checks/test", data=_form(agent.id))
        assert asked.status_code == 200, asked.text
        assert 'hx-trigger="every 1s"' in asked.text
        (order,) = await orders(client, agent.id)
        assert order["check"]["timeout_seconds"] == 9
        hostile = {**FAILED, "error": "<script>alert(1)</script>"}
        await answer(client, order["run_id"], hostile)
        shown = await web.get(f"/checks/runs/{order['run_id']}")
    assert "hx-trigger" not in shown.text
    assert "Failed" in shown.text and "Not stored" in shown.text
    assert "&lt;script&gt;" in shown.text and "<script>" not in shown.text
    assert await db.scalar(select(func.count()).select_from(Check)) == 0


async def test_a_refusal_is_shown_in_the_forms_own_place(db: AsyncSession) -> None:
    agent = await add_agent(db, features=[])
    async with web_client_as(db, "editor") as web:
        old = await web.post("/checks/test", data=_form(agent.id))
        bad = await web.post("/checks/test", data=_form(agent.id, target=""))
    assert (old.status_code, bad.status_code) == (422, 422)
    assert old.headers["HX-Error-Swap"] == "true"
    assert "update it" in old.text and "target" in bad.text


async def test_an_edit_names_its_agent_and_the_panel_runs_the_check(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    check = make_check(agent_id=agent.id, check_type="tcp", target="h.example.com:1")
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web, api() as client:
        edit = await web.get(f"/checks/{check.id}/edit-form")
        assert f'hx-post="/checks/{check.id}/test"' in edit.text
        # An edit is tried on the check's own agent, which its form does not post.
        form = _form(agent.id, check_type="tcp", target="new.example.com:2")
        del form["agent_id"]
        tried = await web.post(
            f"/checks/{check.id}/test", data=form | {"display_name": "renamed"}
        )
        assert tried.status_code == 200, tried.text
        (order,) = await orders(client, agent.id)
        assert (order["check"]["target"], order["report"]) == (
            "new.example.com:2",
            False,
        )
        await answer(client, order["run_id"], FAILED)
        panel = await web.get(f"/check/{check.id}")
        assert f'hx-post="/checks/{check.id}/run"' in panel.text
        ran = await web.post(f"/checks/{check.id}/run")
        assert ran.status_code == 200, ran.text
        (order,) = await orders(client, agent.id)
    assert (order["check"]["id"], order["report"]) == (str(check.id), True)
    async with web_client_as(db, "viewer") as web:
        assert "/run" not in (await web.get(f"/check/{check.id}")).text


@pytest.mark.parametrize(
    ("result", "will_retry", "shown"),
    [
        (PASSED, False, ["Passed in 12 ms", "Stored as this check"]),
        (FAILED, True, ["Failed", "The first attempt"]),
        (None, False, [NOT_ANSWERED]),
    ],
    ids=["passed", "retried", "never-answered"],
)
async def test_how_an_enabled_checks_run_ended(
    db: AsyncSession, result: dict[str, Any] | None, will_retry: bool, shown: list[str]
) -> None:
    agent = await add_agent(db)
    check = make_check(agent_id=agent.id, check_type="http", target="https://192.0.2.1")
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web, api() as client:
        await web.post(f"/checks/{check.id}/run")
        (order,) = await orders(client, agent.id)
        if result is None:
            await db.execute(update(CheckRun).values(expires_at=utc_now()))
        else:
            await answer(client, order["run_id"], result, will_retry=will_retry)
        page = (await web.get(f"/checks/runs/{order['run_id']}")).text
    assert "hx-trigger" not in page
    for words in shown:
        assert words in page
