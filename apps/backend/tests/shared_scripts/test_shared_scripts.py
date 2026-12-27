"""Synthetic scripts that several checks run: an admin's alone to write and to point a
check at, changed for every check at once, and never taken from under one."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.mcp_tool_call_model import MCPToolCall
from app.schemas.check_schema import CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SCRIPT_PARAMS
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.check_runs import (
    PASSED,
    add_agent,
    answer,
    api,
    http_body,
    orders,
    token_of,
)
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    SECRETS,
    VALUE,
    caller,
    given,
    holder,
    make_secret,
    served,
)

pytestmark = pytest.mark.integration

SCRIPTS = "/api/v1/admin/scripts"
CODE = """async def run_check(page, target, params):
    await page.goto(target)
    return {"status": "success", "steps": [params["heading"]]}"""
OWN = """async def run_check(page):
    return {"status": "success"}"""
PARAMS = {"heading": "Overview"}


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _script(api: AsyncClient, name: str = "dash", code: str = CODE) -> Response:
    return await api.post(SCRIPTS, json={"name": name, "script_code": code})


async def _check(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "dash",
            "check_type": "synthetic",
            "target": "https://127.0.0.1/",
            **fields,
        },
    )


async def test_checks_run_the_script_they_name_on_their_own_target(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    script = await _script(admin)
    assert script.status_code == 201, script.text
    made = await _check(admin, agent, script_ref="dash", script_params=PARAMS)
    assert made.status_code == 201, made.text
    assert api_body(made)["script_ref"] == "dash"
    assert api_body(made)["script_code"] is None

    check = await served(db, agent)
    assert check["script_code"] == CODE
    assert check["script_params"] == PARAMS

    one = f"{SCRIPTS}/{api_body(script)['id']}"
    agent.checks_updated_at = None
    await db.flush()
    changed = await admin.patch(one, json={"script_code": f"{CODE}  # two"})
    assert changed.status_code == 200, changed.text
    assert (api_body(changed)["check_count"], api_body(changed)["agent_count"]) == (
        1,
        1,
    )
    assert (await served(db, agent))["script_code"].endswith("# two")
    await db.refresh(agent)
    assert agent.checks_updated_at is not None


async def test_only_an_admin_with_the_scope_writes_or_points_at_one(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    editor, viewer = await caller(db, "editor"), await caller(db, "viewer")
    read_write = await caller(db, "admin", ("*:read", "*:write"))
    one = f"{SCRIPTS}/{api_body(await _script(admin))['id']}"
    check = api_body(
        await _check(admin, agent, script_ref="dash", script_params=PARAMS)
    )

    for other in (editor, viewer, read_write):
        assert (await _script(other, "mine")).status_code == 403
        assert (await other.patch(one, json={"script_code": OWN})).status_code == 403
        assert (await other.delete(one)).status_code == 403
        assert (await _check(other, agent, script_ref="dash")).status_code == 403
        for change in ({"script_ref": "dash"}, {"script_params": {}}, {"tags": ["x"]}):
            sent = await other.patch(f"{CHECKS}/{check['id']}", json=change)
            assert sent.status_code == 403, sent.text
    assert (await editor.get(one)).status_code == 200
    assert (await viewer.get(one)).status_code == 403
    seen = api_body(await viewer.get(f"{CHECKS}/{check['id']}"))
    assert seen["script_params"] is None


@pytest.mark.parametrize(
    "code",
    [
        f"import os\n{OWN}",
        "async def run_check(target): return {}",
        "async def run_check(page, params, target): return {}",
        "async def run_check(page, target, params, more): return {}",
        "def run_check(page): return {}",
        "nothing",
    ],
)
async def test_a_shared_script_is_held_to_what_a_checks_own_is(
    db: AsyncSession, code: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    assert (await _script(admin, code=code)).status_code == 422
    assert (await _check(admin, agent, script_code=code)).status_code == 422
    one = f"{SCRIPTS}/{api_body(await _script(admin))['id']}"
    assert (await admin.patch(one, json={"script_code": code})).status_code == 422


async def test_one_script_takes_the_others_place(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    one = f"{CHECKS}/{api_body(await _check(admin, agent, script_code=OWN))['id']}"

    both = await admin.patch(one, json={"script_ref": "dash", "script_code": OWN})
    assert both.status_code == 422
    shared = api_body(await admin.patch(one, json={"script_ref": "dash"}))
    assert (shared["script_ref"], shared["script_code"]) == ("dash", None)
    none = await admin.patch(one, json={"script_ref": None})
    assert none.status_code == 422, none.text
    own = api_body(await admin.patch(one, json={"script_code": OWN}))
    assert (own["script_ref"], own["script_code"]) == (None, OWN)
    missing = await admin.patch(one, json={"script_ref": "nobody"})
    assert missing.status_code == 422
    assert "nobody" in missing.json()["message"]


async def test_one_that_checks_run_is_not_deleted(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    one = f"{SCRIPTS}/{api_body(await _script(admin))['id']}"
    check = api_body(await _check(admin, agent, script_ref="dash"))

    refused = await admin.delete(one)
    assert refused.status_code == 409, refused.text
    assert "1 check" in refused.json()["message"]
    ping = {"check_type": "ping", "target": "192.0.2.5"}
    retyped = await admin.patch(f"{CHECKS}/{check['id']}", json=ping)
    assert retyped.status_code == 200, retyped.text
    assert (await admin.delete(one)).status_code == 204


async def test_an_agent_that_cannot_hand_them_over_is_never_given_the_check(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    old = tuple(f for f in AGENT_FEATURES if f != FEATURE_SCRIPT_PARAMS)
    for fields in (
        {"script_ref": "dash"},
        {"script_code": CODE},
        {"script_code": OWN, "script_params": PARAMS},
    ):
        made = await _check(admin, agent, **fields)
        assert made.status_code == 201, made.text
        with pytest.raises(ValueError, match="not enough values"):
            await served(db, agent, old)
        await admin.delete(f"{CHECKS}/{api_body(made)['id']}")
    # One written for a page alone runs on any agent.
    plain = api_body(await _check(admin, agent, script_code=OWN))
    assert (await served(db, agent, old))["id"] == plain["id"]

    agent.features = list(old)
    await db.flush()
    refused = await admin.patch(f"{CHECKS}/{plain['id']}", json={"script_ref": "dash"})
    assert refused.status_code == 422, refused.text
    assert "agent" in refused.json()["message"]


async def test_a_script_is_given_a_secret_only_with_leave(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    asks = {"script_code": CODE, "script_params": PARAMS, "script_secrets": ["db"]}

    refused = await _check(admin, agent, **asks)
    assert refused.status_code == 422, refused.text
    assert "scripts" in refused.json()["message"]
    as_text = {**asks, "script_params": {"k": "{{secret:db}}"}}
    assert (await _check(admin, agent, **as_text)).status_code == 422

    leave = {"allow_scripts": True, "secret_value": VALUE}
    await admin.patch(f"{SECRETS}/{secret['id']}", json=leave)
    made = await _check(admin, agent, **asks)
    assert made.status_code == 201, made.text
    assert (await given(db, agent))["value"] == VALUE
    assert (await admin.delete(f"{SECRETS}/{secret['id']}")).status_code == 409


async def test_a_bulk_change_points_every_check_a_filter_finds_at_it(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    for number in range(3):
        made = await _check(
            admin, agent, display_name=f"dash-{number}", script_code=OWN, tags=["dash"]
        )
        assert made.status_code == 201, made.text
    path = f"{CHECKS}/bulk/modify"
    chosen = {"filters": {"tag": "dash"}, "expected_count": 3, "script_ref": "dash"}
    editor = await caller(db, "editor")
    assert (await editor.post(path, json=chosen)).status_code == 403
    missing = await admin.post(path, json={**chosen, "script_ref": "nobody"})
    assert missing.status_code == 422
    queued = await admin.post(path, json={**chosen, "script_params": PARAMS})
    assert queued.status_code == 202, queued.text

    # What the queued job does with it.
    outcome = await CheckCoreService.bulk_modify(
        db,
        list(await db.scalars(select(Check.id))),
        CheckUpdate(script_ref="dash", script_params=PARAMS),
        actor_is_admin=True,
    )
    assert (outcome["success_count"], outcome["errors"]) == (3, [])
    assert api_body(await admin.get(SCRIPTS))["items"][0]["check_count"] == 3

    ping = await _check(
        admin,
        agent,
        display_name="ping",
        check_type="ping",
        target="192.0.2.5",
        tags=["dash"],
    )
    assert ping.status_code == 201
    mixed = await admin.post(path, json={**chosen, "expected_count": 4})
    assert mixed.status_code == 422, mixed.text
    assert "not synthetic" in mixed.json()["message"]


async def test_a_clone_and_an_import_name_the_script(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    check = api_body(
        await _check(admin, agent, script_ref="dash", script_params=PARAMS)
    )
    clones = f"{CHECKS}/{check['id']}/clone"
    clone = api_body(await admin.post(clones, json={"display_name": "copy"}))
    assert (clone["script_ref"], clone["script_params"]) == ("dash", PARAMS)
    own = api_body(
        await admin.post(clones, json={"display_name": "own", "script_code": OWN})
    )
    assert (own["script_ref"], own["script_code"]) == (None, OWN)

    document = await CheckTransferCoreService.export_document(db, agent.id)
    entries = document.model_dump(mode="json")["checks"]
    (entry,) = [e for e in entries if e["name"] == "dash"]
    assert (entry["script_ref"], entry["script_code"]) == ("dash", None)
    for sent, overwrite in ((entry, True), ({**entry, "name": "new"}, False)):
        again = await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, [sent], overwrite, actor_is_admin=True
        )
        assert again["errors"] == []
    absent = await CheckTransferCoreService.bulk_import_checks(
        db,
        agent.id,
        [{**entry, "name": "x", "script_ref": "nobody"}],
        False,
        actor_is_admin=True,
    )
    assert "nobody" in absent["errors"][0]["error"]


async def test_the_pages_make_one_and_say_what_a_change_reaches(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    async with await _signed_in(db, "admin") as web:
        posted = {"name": "dash", "script_code": CODE.replace("\n", "\r\n")}
        made = await web.post("/settings/scripts", data=posted)
        assert made.status_code == 200, made.text
        script = api_body(await admin.get(SCRIPTS))["items"][0]
        assert script["script_code"] == CODE
        made = await _check(admin, agent, script_code=OWN)
        check = await db.get(Check, UUID(api_body(made)["id"]))
        assert check is not None

        fields = _posted((await web.get(f"/checks/{check.id}/edit-form")).text)
        typed = {"script_ref": "dash", "script_params": '{"heading": "x"}'}
        chosen = [(name, typed.get(name, value)) for name, value in fields]
        assert await _save(web, check, "update", chosen) == 200
        await db.refresh(check)
        assert (check.script_ref, check.script_params) == ("dash", {"heading": "x"})
        # Saved again as it opens, nothing changes.
        fields = _posted((await web.get(f"/checks/{check.id}/edit-form")).text)
        assert await _save(web, check, "update", fields) == 200
        await db.refresh(check)
        assert (check.script_ref, check.script_params) == ("dash", {"heading": "x"})

        page = await web.get("/settings/scripts")
        assert "1 check on 1 agent" in page.text
        form = await web.get(f"/settings/scripts/{script['id']}/edit")
        assert "1 check</strong>" in form.text
        assert "1 agent</strong>" in form.text
    async with await _signed_in(db, "editor") as web:
        assert (await web.get("/settings/scripts")).status_code == 307


async def test_the_page_offers_to_delete_only_a_script_no_check_runs(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    made = await admin.post(
        SCRIPTS,
        json={"name": "dash", "script_code": CODE, "description": "every dashboard"},
    )
    script = api_body(made)
    delete = f'/settings/scripts/{script["id"]}"'
    async with await _signed_in(db, "admin") as web:
        page = (await web.get("/settings/scripts")).text
        assert "every dashboard" in page
        assert delete in page

        used = await _check(admin, agent, script_ref="dash", script_params=PARAMS)
        assert used.status_code == 201, used.text
        assert delete not in (await web.get("/settings/scripts")).text


async def test_the_tools_do_the_same_and_the_audit_keeps_no_code(
    db: AsyncSession,
) -> None:
    _, token = await user_with_token(db, "admin", ["*"])
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        made = await mcp.ok("create_script", name="dash", script_code=CODE)
        await mcp.ok(
            "update_script", script_id=made["id"], changes={"script_code": OWN}
        )
        assert (await mcp.ok("get_script", script_id=made["id"]))["check_count"] == 0
        assert len((await mcp.ok("list_scripts"))["items"]) == 1
        await mcp.ok("delete_script", script_id=made["id"])
    kept = str([call.arguments for call in await db.scalars(select(MCPToolCall))])
    assert "run_check" not in kept
    assert "dash" in kept


async def test_one_is_tried_and_run_now_as_it_is_then(db: AsyncSession) -> None:
    admin = await caller(db)
    agent = await add_agent(db, recovery_secret_hash="s")
    one = f"{SCRIPTS}/{api_body(await _script(admin))['id']}"
    who = await token_of(db, "admin")
    body = http_body(
        agent.id,
        check_type="synthetic",
        target="https://127.0.0.1/",
        script_ref="dash",
        script_params=PARAMS,
    )
    async with api() as client:
        saved = await client.post(CHECKS, json=body, headers=who)
        assert saved.status_code == 201, saved.text
        now = f"{CHECKS}/{api_body(saved)['id']}/run"
        for asked in (
            await client.post(f"{CHECKS}/test", json=body, headers=who),
            await client.post(now, headers=who),
        ):
            assert asked.status_code == 202, asked.text
            await admin.patch(one, json={"script_code": f"{CODE}  # later"})
            ((run,),) = [await orders(client, agent.id)]
            assert run["check"]["script_code"].endswith("# later")
            assert run["check"]["script_params"] == PARAMS
            assert (await answer(client, run["run_id"], PASSED)).is_success
        gone = {**body, "script_ref": "nobody"}
        refused = await client.post(f"{CHECKS}/test", json=gone, headers=who)
        assert refused.status_code == 422, refused.text
