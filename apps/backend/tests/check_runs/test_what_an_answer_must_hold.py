"""A check that asserts something of its answer, or keeps a failed one, is tried and run
now as it would be once saved: refused on an agent that cannot judge it, judged by the
settings a save stores, and its kept answer read by nobody it is not for."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.kept_answer import KEPT_ANSWER_CHARS
from app.models.alert_decision_model import AlertDecisionQueue
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.check_run_model import CheckRun
from app.models.notification_log_model import NotificationLog
from app.models.user_model import User
from app.shared.agent_protocol import (
    AGENT_FEATURES,
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
)
from fixtures.check_runs import (
    CHECKS,
    FAILED,
    PASSED,
    add_agent,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.factories import make_alert, make_check
from fixtures.web_client import web_client_as
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOLDS = [{"on": "body", "op": "contains", "value": "Welcome"}]
FINDS = [{"query": "status", "op": "eq", "value": "ok"}]
SECRET = "canary-in-the-page"
BLIND = [name for name in AGENT_FEATURES if name != FEATURE_ASSERTIONS]


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


async def _saved(db: AsyncSession, agent_id: UUID, **fields: Any) -> UUID:
    check = make_check(
        agent_id=agent_id,
        **{"check_type": "http", "target": "https://example.com", **fields},
    )
    db.add(check)
    await db.flush()
    return check.id


@pytest.mark.parametrize(
    ("features", "fields", "named"),
    [
        (BLIND, {"assertions": HOLDS}, "assertions"),
        (
            [name for name in AGENT_FEATURES if name != FEATURE_ACCEPTED_STATUSES],
            {"accepted_statuses": ["200", "3xx"]},
            "accepted statuses",
        ),
    ],
)
async def test_an_agent_that_cannot_judge_it_is_refused_by_name(
    db: AsyncSession,
    client: AsyncClient,
    features: list[str],
    fields: dict[str, Any],
    named: str,
) -> None:
    old = await add_agent(db, features=features, agent_name="old-one")
    editor = await token_of(db, "editor")
    saved = await _saved(db, old.id, check_config=fields)

    tried = await client.post(
        f"{CHECKS}/test", json=http_body(old.id, **fields), headers=editor
    )
    ran = await client.post(f"{CHECKS}/{saved}/run", headers=editor)
    plain = await client.post(f"{CHECKS}/test", json=http_body(old.id), headers=editor)
    assert (tried.status_code, ran.status_code, plain.status_code) == (422, 422, 202)
    for refused in (tried, ran):
        assert named in refused.text and "update it" in refused.text


async def test_a_saved_check_given_assertions_meanwhile_is_not_run_blind(
    db: AsyncSession, client: AsyncClient
) -> None:
    old = await add_agent(db, features=BLIND)
    editor = await token_of(db, "editor")
    check_id = await _saved(db, old.id)
    asked = await client.post(f"{CHECKS}/{check_id}/run", headers=editor)
    await db.execute(
        update(Check)
        .where(Check.id == check_id)
        .values(check_config={"assertions": HOLDS})
    )
    assert await orders(client, old.id) == []
    run = await client.get(f"{CHECKS}/runs/{api_body(asked)['id']}", headers=editor)
    assert api_body(run)["status"] == "failed"


async def test_the_agent_is_handed_what_a_save_would_store(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    body = http_body(
        agent.id,
        check_type="json",
        assertions=FINDS,
        keep_failed_answer=True,
        json_path="",
        expected_value="",
    )
    editor = await token_of(db, "editor")
    asked = await client.post(f"{CHECKS}/test", json=body, headers=editor)
    assert asked.status_code == 202, asked.text
    (order,) = await orders(client, agent.id)
    check = order["check"]
    assert (check["assertions"], check["keep_failed_answer"]) == (FINDS, True)
    # A blank path is none, or the agent would ask it of the answer.
    assert check.get("json_path") is None
    assert check.get("expected_value") is None


@pytest.mark.parametrize(
    "fields",
    [
        {"assertions": HOLDS, "http_method": "HEAD"},
        {"assertions": FINDS},
        {"assertions": [{"on": "body", "op": "matches", "value": "("}]},
        {"assertions": HOLDS * 21},
    ],
    ids=["head", "a-query-on-a-page", "no-pattern", "too-many"],
)
async def test_what_a_save_refuses_is_not_tried(
    db: AsyncSession, client: AsyncClient, fields: dict[str, Any]
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    body = http_body(agent.id, **fields)
    tried = await client.post(f"{CHECKS}/test", json=body, headers=editor)
    made = await client.post(CHECKS, json=body, headers=editor)
    assert (tried.status_code, made.status_code) == (422, 422)
    assert await db.scalar(select(func.count()).select_from(CheckRun)) == 0


@pytest.mark.parametrize("keeps", [True, False])
@pytest.mark.parametrize("how", ["tried", "disabled"])
async def test_a_kept_answer_is_read_with_the_run_and_stored_nowhere_else(
    db: AsyncSession, client: AsyncClient, how: str, keeps: bool
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    if how == "tried":
        body = http_body(agent.id, keep_failed_answer=keeps)
        asked = await client.post(f"{CHECKS}/test", json=body, headers=editor)
    else:
        check_id = await _saved(
            db, agent.id, enabled=False, check_config={"keep_failed_answer": keeps}
        )
        asked = await client.post(f"{CHECKS}/{check_id}/run", headers=editor)
    assert asked.status_code == 202, asked.text
    (order,) = await orders(client, agent.id)
    page = f"{SECRET} " + "x" * KEPT_ANSWER_CHARS
    await answer(client, order["run_id"], {**FAILED, "response_data": page})

    url = f"{CHECKS}/runs/{order['run_id']}"
    shown = api_body(await client.get(url, headers=editor))["result"]["response_data"]
    assert shown == (page[:KEPT_ANSWER_CHARS] if keeps else None)
    raw = await db.scalar(text("SELECT result FROM check_runs"))
    assert raw and SECRET not in raw
    assert await db.scalar(select(func.count()).select_from(CheckResult)) == 0

    viewer = await client.get(url, headers=await token_of(db, "viewer"))
    assert viewer.status_code == 403 and SECRET not in viewer.text
    # Who asked is a viewer now: the run is read by an editor's role alone.
    await db.execute(update(User).where(User.role == "editor").values(role="viewer"))
    demoted = await client.get(url, headers=editor)
    assert demoted.status_code == 403 and SECRET not in demoted.text


async def test_a_run_that_passed_keeps_no_answer(
    db: AsyncSession, client: AsyncClient
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    body = http_body(agent.id, keep_failed_answer=True)
    await client.post(f"{CHECKS}/test", json=body, headers=editor)
    (order,) = await orders(client, agent.id)
    await answer(client, order["run_id"], {**PASSED, "response_data": SECRET})
    run = await client.get(f"{CHECKS}/runs/{order['run_id']}", headers=editor)
    assert api_body(run)["result"]["response_data"] is None


@pytest.mark.parametrize("how", ["tried", "disabled"])
async def test_a_failure_under_a_chain_is_no_ones_news(
    db: AsyncSession, client: AsyncClient, how: str
) -> None:
    agent = await add_agent(db)
    editor = await token_of(db, "editor")
    db.add(make_alert(is_global=True))
    top = await _saved(db, agent.id, display_name="top")
    middle = await _saved(db, agent.id, display_name="middle", depends_on_check_id=top)
    if how == "tried":
        body = http_body(agent.id, depends_on_check_id=str(middle))
        asked = await client.post(f"{CHECKS}/test", json=body, headers=editor)
    else:
        last = await _saved(
            db,
            agent.id,
            display_name="last",
            depends_on_check_id=middle,
            enabled=False,
        )
        asked = await client.post(f"{CHECKS}/{last}/run", headers=editor)
    assert asked.status_code == 202, asked.text
    (order,) = await orders(client, agent.id)
    assert order["report"] is False
    await answer(client, order["run_id"], FAILED)
    for table in (CheckResult, AlertDecisionQueue, NotificationLog):
        assert await db.scalar(select(func.count()).select_from(table)) == 0


def _posted(**fields: Any) -> dict[str, Any]:
    return {
        "check_type": "http",
        "display_name": "x",
        "target": "https://example.com",
        "interval": "60",
        "http_method": "GET",
        "expected_status": "200",
        **fields,
    }


async def test_the_form_tries_its_assertions_and_shows_the_kept_answer(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    form = _posted(
        agent_id=str(agent.id),
        timeout_seconds="9",
        assertions="",
        assertion_on=["title", "body"],
        assertion_op=["contains", "not_contains"],
        assertion_value=["Welcome", "Maintenance"],
        keep_failed_answer=["false", "true"],
    )
    async with web_client_as(db, "editor") as web, api() as client:
        asked = await web.post("/checks/test", data=form)
        assert asked.status_code == 200, asked.text
        (order,) = await orders(client, agent.id)
        assert order["check"]["assertions"] == [
            {"on": "title", "op": "contains", "value": "Welcome"},
            {"on": "body", "op": "not_contains", "value": "Maintenance"},
        ]
        assert order["check"]["keep_failed_answer"] is True
        page = {**FAILED, "response_data": "<b>canary</b>"}
        await answer(client, order["run_id"], page)
        shown = await web.get(f"/checks/runs/{order['run_id']}")
        blank = await web.post(
            "/checks/test", data={**form, "assertion_value": ["Welcome", ""]}
        )
    assert "&lt;b&gt;canary&lt;/b&gt;" in shown.text and "<b>canary" not in shown.text
    assert blank.status_code == 422 and "assertion" in blank.text.lower()


@pytest.mark.parametrize("mode", ["edit", "clone"])
async def test_an_assertion_nobody_changed_is_tried_as_it_is_stored(
    db: AsyncSession, mode: str
) -> None:
    agent = await add_agent(db)
    stored = [{"on": "body", "op": "contains", "value": "one\ntwo"}]
    check_id = await _saved(db, agent.id, check_config={"assertions": stored})
    form = _posted(
        assertion_on="body",
        assertion_op="contains",
        # As a browser posts any line break.
        assertion_value="one\r\ntwo",
    )
    async with web_client_as(db, "editor") as web, api() as client:
        page = await web.get(f"/checks/{check_id}/{mode}-form")
        url = f"/checks/{check_id}/test"
        if mode == "clone":
            url = f"/checks/test?source_id={check_id}"
            form["agent_id"] = str(agent.id)
        assert f'hx-post="{url}"' in page.text
        asked = await web.post(url, data=form)
        assert asked.status_code == 200, asked.text
        (order,) = await orders(client, agent.id)
    assert order["check"]["assertions"] == stored
    # Saved with its timeout left blank, it runs at the agent's own.
    assert order["check"]["timeout_seconds"] == 5


async def test_a_synthetic_clone_is_tried_with_its_sources_script(
    db: AsyncSession,
) -> None:
    agent = await add_agent(db)
    script = "async def run_check(page):\n    return {'status': 'success'}\n"
    check_id = await _saved(db, agent.id, check_type="synthetic", script_code=script)
    form = _posted(check_type="synthetic", agent_id=str(agent.id), script_code="")
    url = f"/checks/test?source_id={check_id}"
    async with web_client_as(db, "admin") as web, api() as client:
        asked = await web.post(url, data=form)
        assert asked.status_code == 200, asked.text
        (order,) = await orders(client, agent.id)
    assert order["check"]["script_code"].strip() == script.strip()
    async with web_client_as(db, "editor") as web:
        refused = await web.post(url, data=form)
    assert refused.status_code == 403
