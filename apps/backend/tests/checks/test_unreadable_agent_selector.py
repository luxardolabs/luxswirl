"""An agent selector is read by its shape: a stored one no rule can read matches no
agent, so it never fails an agent's own requests or the silence alerts, and a write
refuses one."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from app.core.check_placement import selects, unreadable
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.schemas.import_export_schema import CheckExport
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_client import make_mcp_token
from pydantic import ValidationError
from sqlalchemy import select

GOOD = {"tags": ["prod"]}
BAD = {"tags": 5}
SELECTORS = pytest.mark.parametrize("selector", [GOOD, BAD], ids=["control", "bad"])


@pytest_asyncio.fixture
async def http(worker_db) -> AsyncIterator[httpx.AsyncClient]:
    limiter.reset()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
    ) as c:
        yield c
    limiter.reset()


async def _add(maker, row: Any) -> UUID:
    async with maker() as s:
        s.add(row)
        await s.commit()
        row_id: UUID = row.id
        return row_id


def _placed(agent_id: UUID, selector: Any, **fields: Any) -> Check:
    return make_check(
        agent_id=agent_id,
        assignment_mode="replicate",
        agent_selector=selector,
        **fields,
    )


async def _tagged_agent(maker) -> tuple[UUID, dict[str, str]]:
    agent_id = await _add(maker, make_agent(approval_status="pending", tags=["prod"]))
    async with maker() as s:
        _, key = await AgentCoreService.approve_agent(s, agent_id, actor_is_admin=True)
        await s.commit()
    return agent_id, {"Authorization": f"Bearer {key}"}


@pytest.mark.integration
@SELECTORS
@pytest.mark.parametrize("request_kind", ["checks", "heartbeat", "report"])
async def test_a_tagged_agents_requests_are_answered(
    worker_db, http, selector: dict[str, Any], request_kind: str
) -> None:
    owner = await _add(worker_db, make_agent())
    agent_id, key = await _tagged_agent(worker_db)
    own = await _add(worker_db, make_check(agent_id=agent_id, display_name="own"))
    await _add(worker_db, _placed(owner, selector))
    now = utc_now().isoformat()
    if request_kind == "checks":
        got = await http.get(
            "/api/v1/agent/checks", params={"agent_id": str(agent_id)}, headers=key
        )
    elif request_kind == "heartbeat":
        got = await http.post(
            "/api/v1/agent/heartbeat",
            json={"agent_id": str(agent_id), "timestamp": now},
            headers=key,
        )
    else:
        result = {
            "check_id": str(own),
            "display_name": "own",
            "check_type": "ping",
            "target": "127.0.0.1",
            "timestamp": now,
            "success": True,
        }
        got = await http.post(
            "/api/v1/agent/reports",
            json={"agent_id": str(agent_id), "checks": [result]},
            headers=key,
        )
    assert got.status_code < 300, (got.status_code, got.text[:200])


@pytest.mark.integration
async def test_the_silence_pass_judges_the_other_checks_and_names_the_bad_one(
    worker_db, app_logs: list[logging.LogRecord]
) -> None:
    agent_id = await _add(worker_db, make_agent(tags=["prod"]))
    own = await _add(worker_db, make_check(agent_id=agent_id, display_name="own"))
    bad = await _add(worker_db, _placed(agent_id, BAD, display_name="bad"))
    async with worker_db() as s:
        found = await AgentAssignmentCoreService.assigned_agents_by_check(s)
    assert {c.id: [a.id for a in agents] for c, agents, _ in found} == {
        own: [agent_id],
        bad: [],
    }
    assert [getattr(r, "check_id", None) for r in app_logs] == [str(bad)]


@pytest.mark.integration
@pytest.mark.parametrize("path", ["api-create", "api-patch", "web-create", "web-edit"])
async def test_a_write_of_an_unreadable_selector_is_refused(
    worker_db, http, path: str
) -> None:
    """With a tagged agent active, whose match would read it."""
    agent_id = await _add(worker_db, make_agent(tags=["prod"]))
    old = await _add(worker_db, make_check(agent_id=agent_id, display_name="old"))
    fields = {"assignment_mode": "replicate", "agent_selector": BAD}
    new = {"agent_id": str(agent_id), "check_type": "ping", "target": "127.0.0.1"}
    if path.startswith("api"):
        async with worker_db() as s:
            _, token = await make_mcp_token(s, "editor", ["*"])
            await s.commit()
        head = {"Authorization": f"Bearer {token}"}
        if path == "api-create":
            body = {**new, "display_name": "new", **fields}
            got = await http.post("/api/v1/admin/checks", json=body, headers=head)
        else:
            got = await http.patch(
                f"/api/v1/admin/checks/{old}", json=fields, headers=head
            )
        assert got.status_code == 422, (got.status_code, got.text[:200])
        assert "agent_selector" in got.text
    else:
        async with worker_db() as s:
            user = make_user(role="editor")
            s.add(user)
            await s.flush()
            _, session = await AuthCoreService().create_session(s, user.id)
            await s.commit()
        http.cookies.set(settings.security.session_cookie_name, session)
        form = {
            **new,
            "display_name": "new",
            "interval": "60",
            "timeout_seconds": "10",
            **fields,
            "agent_selector": json.dumps(BAD),
        }
        url = "/checks/create" if path == "web-create" else f"/checks/{old}/update"
        got = await http.post(url, data=form, headers={"HX-Request": "true"})
        assert got.status_code < 500, (got.status_code, got.text[:200])
    async with worker_db() as s:
        assert list(await s.scalars(select(Check.agent_selector))) == [None]


@pytest.mark.integration
@pytest.mark.parametrize(
    "change", [{"display_name": "new"}, {"agent_selector": GOOD}], ids=str
)
async def test_a_check_holding_one_can_be_edited(
    worker_db, http, change: dict[str, Any]
) -> None:
    agent_id = await _add(worker_db, make_agent(tags=["prod"]))
    bad = await _add(worker_db, _placed(agent_id, BAD))
    async with worker_db() as s:
        _, token = await make_mcp_token(s, "editor", ["*"])
        await s.commit()
    got = await http.patch(
        f"/api/v1/admin/checks/{bad}",
        json=change,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert got.status_code == 200, (got.status_code, got.text[:200])


NO_OBJECT = pytest.mark.parametrize(
    "stored", [5, 0, True, "prod", "", ["prod"], [], [["tags", ["prod"]]]], ids=repr
)


@NO_OBJECT
def test_a_selector_that_is_no_object_matches_nothing(stored: Any) -> None:
    assert not selects(stored, "prod", ["prod"])
    assert unreadable(stored)


@pytest.mark.integration
@NO_OBJECT
async def test_a_check_holding_no_object_is_still_served_and_mended(
    worker_db, http, stored: Any
) -> None:
    agent_id, key = await _tagged_agent(worker_db)
    bad = await _add(worker_db, _placed(agent_id, stored))
    async with worker_db() as s:
        _, token = await make_mcp_token(s, "admin", ["*"])
        user = make_user(role="admin")
        s.add(user)
        await s.flush()
        _, session = await AuthCoreService().create_session(s, user.id)
        await s.commit()
    head = {"Authorization": f"Bearer {token}"}
    asked = {"agent_id": str(agent_id)}
    served = await http.get("/api/v1/agent/checks", params=asked, headers=key)
    assert (served.status_code, served.json()["data"]["checks"]) == (200, [])
    one = f"/api/v1/admin/checks/{bad}"
    for path in (
        "/api/v1/admin/checks",
        one,
        f"/api/v1/admin/agents/{agent_id}/checks/export",
    ):
        got = await http.get(path, headers=head)
        assert got.status_code == 200, (path, got.text[:200])
    cookie = {"Cookie": f"{settings.security.session_cookie_name}={session}"}
    for path in ("/dashboard", f"/checks/{bad}/edit-form"):
        page = await http.get(path, headers={**cookie, "HX-Request": "true"})
        assert page.status_code == 200, (path, page.text[:200])
    renamed = await http.patch(one, json={"display_name": "new"}, headers=head)
    assert renamed.status_code == 200, renamed.text[:200]
    mended = await http.patch(one, json={"agent_selector": GOOD}, headers=head)
    assert mended.json()["data"]["agent_selector"] == GOOD


@pytest.mark.parametrize("name", ["east", None], ids=["named", "unnamed"])
@pytest.mark.parametrize(
    ("selector", "matches"),
    [
        ({"tags": ["prod"]}, True),
        ({"tags": ["prod", "x"], "match_mode": "any"}, True),
        ({"tags": ["prod", "x"], "match_mode": "all"}, False),
        ({"tags": [], "match_mode": "any"}, False),
        ({"agent_ids": None, "tags": ["prod"]}, True),
        ({"tags": None}, False),
        ({"tags": 5}, False),
        ({"tags": True}, False),
        ({"tags": "p"}, False),
        ({"tags": {"prod": 1}}, False),
        ({"tags": [["prod"]]}, False),
        ({"tags": [{"a": 1}]}, False),
        ({"tags": ["prod", 5], "match_mode": "any"}, False),
        ({"agent_ids": None}, False),
        ({"agent_ids": 5}, False),
        ({"agent_ids": "xeastx"}, False),
        ({"agent_ids": [5, None]}, False),
        ({"agent_ids": [["east"]]}, False),
        ({"region": "eu"}, False),
    ],
    ids=str,
)
def test_the_matcher_reads_any_stored_shape(
    selector: dict[str, Any], matches: bool, name: str | None
) -> None:
    agent = make_agent(agent_name=name, tags=["prod", "p"])
    assert AgentAssignmentCoreService.agent_matches_selector(agent, selector) is matches


def _create(selector: object) -> object:
    return CheckCreate.model_validate(
        {
            "display_name": "c",
            "check_type": "ping",
            "target": "h",
            "assignment_mode": "replicate",
            "agent_selector": selector,
        }
    ).agent_selector


def _update(selector: object) -> object:
    return CheckUpdate.model_validate({"agent_selector": selector}).agent_selector


def _import(selector: object) -> object:
    return CheckExport.model_validate(
        {
            "name": "c",
            "check_type": "ping",
            "target": "h",
            "assignment_mode": "replicate",
            "agent_selector": selector,
        }
    ).agent_selector


@pytest.mark.parametrize("write", [_create, _update, _import])
class TestWhatAWriteTakes:
    @pytest.mark.parametrize(
        "selector",
        [
            {"tags": 5},
            {"tags": "prod"},
            {"tags": ["prod", 5]},
            {"agent_ids": "east"},
            {"agent_ids": [None]},
            {"tags": ["prod"], "match_mode": "none"},
            {"tags": ["prod"], "match_mode": ["any"]},
        ],
        ids=str,
    )
    def test_a_selector_no_rule_reads_is_refused(self, write, selector) -> None:
        with pytest.raises(ValidationError, match="agent_selector"):
            write(selector)

    @pytest.mark.parametrize(
        ("selector", "stored"),
        [
            ({"tags": ["prod"]}, {"tags": ["prod"]}),
            ({"agent_ids": ["east"], "note": 1}, {"agent_ids": ["east"], "note": 1}),
            (
                # What the web form sends with no tag picked.
                {"tags": [], "match_mode": "all"},
                {"tags": [], "match_mode": "all"},
            ),
            (
                {"tags": ["prod"], "agent_ids": None, "match_mode": None},
                {"tags": ["prod"]},
            ),
            (
                {"tags": ["prod"], "match_mode": "ALL"},
                {"tags": ["prod"], "match_mode": "all"},
            ),
            (
                {"tags": ["prod"], "match_mode": "Any"},
                {"tags": ["prod"], "match_mode": "any"},
            ),
        ],
        ids=str,
    )
    def test_a_readable_one_is_kept_without_its_nulls(
        self, write, selector, stored
    ) -> None:
        assert write(selector) == stored
