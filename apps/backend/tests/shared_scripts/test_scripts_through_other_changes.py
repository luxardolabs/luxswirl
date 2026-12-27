"""Shared scripts and script parameters through every other path: who may, and what a
move, a form, a rollback, a secret's change or a busy row leaves of them."""

from __future__ import annotations

import importlib.util
from typing import Any
from uuid import UUID, uuid4

import pytest
from _paths import BACKEND_ROOT
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.exceptions import CheckBusyException
from app.core.rate_limit import limiter
from app.crud.check_crud import CheckCRUD
from app.crud.shared_script_crud import SharedScriptCRUD
from app.models.check_model import Check
from app.models.shared_script_model import SharedScript
from app.schemas.check_schema import CheckUpdate
from app.schemas.shared_script_schema import SharedScriptUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.check_runs import add_agent
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from shared_scripts.test_shared_scripts import (
    CODE,
    OWN,
    PARAMS,
    _check,
    _script,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    SECRETS,
    caller,
    holder,
    make_secret,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


# ── who may ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("role", "scopes"),
    [("editor", ("*",)), ("viewer", ("*",)), ("admin", ("*:read", "*:write"))],
)
async def test_no_admin_reaches_no_script(
    db: AsyncSession, role: str, scopes: tuple[str, ...]
) -> None:
    admin, agent = await caller(db), await holder(db)
    who = await caller(db, role, scopes)
    await _script(admin)
    check = api_body(
        await _check(admin, agent, script_ref="dash", script_params=PARAMS)
    )
    http = api_body(await _check(admin, agent, display_name="h", check_type="http"))
    one, plain = f"{CHECKS}/{check['id']}", f"{CHECKS}/{http['id']}"
    body = {
        "agent_id": str(agent.id),
        "display_name": "z",
        "check_type": "synthetic",
        "target": "https://127.0.0.1/",
    }
    ids = {"check_ids": [check["id"]]}
    entry = {
        "name": "h",
        "check_type": "synthetic",
        "target": "https://127.0.0.1/",
        "script_ref": "dash",
    }
    tried = {
        "retype": await who.patch(
            plain, json={"check_type": "synthetic", "script_ref": "dash"}
        ),
        "test ref": await who.post(
            f"{CHECKS}/test", json={**body, "script_ref": "dash"}
        ),
        "test own": await who.post(f"{CHECKS}/test", json={**body, "script_code": OWN}),
        "run": await who.post(f"{one}/run"),
        "clone": await who.post(f"{one}/clone", json={"display_name": "c"}),
        "clone into": await who.post(
            f"{plain}/clone",
            json={"display_name": "c", "check_type": "synthetic", "script_ref": "dash"},
        ),
        "bulk": await who.post(
            f"{CHECKS}/bulk/modify", json={**ids, "script_params": {"a": 1}}
        ),
        "bulk move": await who.post(
            f"{CHECKS}/bulk/modify", json={**ids, "agent_id": str(agent.id)}
        ),
        "import": await who.post(
            f"/api/v1/admin/agents/{agent.id}/checks/import",
            json={"mode": "replace", "checks": [entry]},
        ),
        "export": await who.get(f"/api/v1/admin/agents/{agent.id}/checks/export"),
        "secrets": await who.patch(one, json={"script_secrets": ["db"]}),
        "target": await who.patch(one, json={"target": "https://127.0.0.2/"}),
        "retype away": await who.patch(one, json={"check_type": "http"}),
        "enable": await who.post(f"{one}/disable"),
        "delete": await who.delete(one),
    }
    said = {name: r.status_code for name, r in tried.items()}
    allowed = {k: v for k, v in said.items() if v != 403}
    if role == "admin":
        # An admin's read, before this change too.
        assert allowed.pop("export") == 200
    # An http check takes a script's fields as no fields at all.
    ignored = await who.patch(
        plain, json={"script_ref": "dash", "script_params": {"a": 1}}
    )
    assert ignored.status_code == (403 if role == "viewer" else 200), ignored.text
    row = await db.get(Check, UUID(http["id"]), populate_existing=True)
    assert row is not None
    assert (row.check_type, row.script_id) == ("http", None)
    assert not {"script_ref", "script_params"} & set(row.check_config or {})
    assert allowed == {}


@pytest.mark.parametrize("role", ["editor", "viewer"])
async def test_forms_by_hand(db: AsyncSession, role: str) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    made = api_body(await _check(admin, agent, script_ref="dash", script_params=PARAMS))
    http = api_body(await _check(admin, agent, display_name="h", check_type="http"))
    form = {
        "agent_id": str(agent.id),
        "display_name": "z",
        "check_type": "synthetic",
        "target": "https://127.0.0.1/",
        "interval": "60",
        "script_ref": "dash",
        "script_params": '{"a": 1}',
        "assignment_mode": "manual",
    }
    async with await _signed_in(db, role) as web:
        sent = {
            "create": await web.post("/checks/create", data=form),
            "test": await web.post("/checks/test", data=form),
            "update": await web.post(f"/checks/{made['id']}/update", data=form),
            "retype": await web.post(f"/checks/{http['id']}/update", data=form),
            "clone": await web.post(f"/checks/{http['id']}/clone", data=form),
            "test edit": await web.post(f"/checks/{http['id']}/test", data=form),
            "script new": await web.post(
                "/settings/scripts", data={"name": "e", "script_code": OWN}
            ),
            "scripts": await web.get("/settings/scripts/new"),
        }
        assert all(answer.status_code < 500 for answer in sent.values())
        panels = [
            await web.get(f"/checks/{made['id']}/edit-form"),
            await web.get(f"/check/{made['id']}"),
        ]
        assert panels[1].status_code == 200
        assert not any("Overview" in p.text for p in panels) or role == "editor"
    rows = (
        await db.execute(text("SELECT display_name, check_type FROM checks ORDER BY 1"))
    ).all()
    assert [tuple(r) for r in rows] == [("dash", "synthetic"), ("h", "http")]
    assert (await db.execute(text("SELECT count(*) FROM check_runs"))).scalar() == 0
    assert (await db.execute(text("SELECT count(*) FROM shared_scripts"))).scalar() == 1


async def test_mcp_viewer_and_narrow_admin(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    script = api_body(await _script(admin))
    check = api_body(
        await _check(admin, agent, script_ref="dash", script_params=PARAMS)
    )
    for role, scopes in (
        ("viewer", ["*"]),
        ("admin", ["*:read", "*:write"]),
        ("editor", ["*"]),
    ):
        _, token = await user_with_token(db, role, scopes)
        async with mcp_http() as http:
            mcp = McpCaller(http, token)
            for tool, args in (
                ("get_script", {"script_id": script["id"]}),
                (
                    "update_script",
                    {"script_id": script["id"], "changes": {"script_code": OWN}},
                ),
                ("create_script", {"name": "e", "script_code": OWN}),
                ("delete_script", {"script_id": script["id"]}),
                (
                    "update_check",
                    {"check_id": check["id"], "changes": {"script_params": {}}},
                ),
                (
                    "bulk_update_checks",
                    {
                        "check_ids": [check["id"]],
                        "changes": {"script_params": {"a": 1}},
                    },
                ),
                ("get_check", {"check_id": check["id"]}),
            ):
                refused, said = await mcp.call(tool, **args)
                if tool == "get_script":
                    assert refused is (role == "viewer"), said
                elif tool == "get_check":
                    assert not refused, said
                    assert ("Overview" in said) is (role != "viewer"), said
                    assert "run_check" not in said
                else:
                    assert refused, said
    now = await db.get(SharedScript, UUID(script["id"]), populate_existing=True)
    assert now is not None and now.script_code == CODE


# ── bulk modify that moves too ────────────────────────────────────────────


@pytest.mark.parametrize("moves", [False, True])
async def test_a_bulk_change_that_moves_checks_points_them_at_the_script(
    db: AsyncSession, moves: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    other = await holder(db, "other")
    await _script(admin)
    made = api_body(await _check(admin, agent, script_code=OWN))
    asked = {
        "check_ids": [made["id"]],
        "script_ref": "dash",
        "script_params": PARAMS,
        **({"agent_id": str(other.id)} if moves else {}),
    }
    queued = await admin.post(f"{CHECKS}/bulk/modify", json=asked)
    assert queued.status_code == 202, queued.text
    outcome = await CheckCoreService.bulk_modify(
        db,
        [UUID(made["id"])],
        CheckUpdate(script_ref="dash", script_params=PARAMS),
        new_agent_id=other.id if moves else None,
        actor_is_admin=True,
    )
    assert (outcome["success_count"], outcome["errors"]) == (1, [])
    now = api_body(await admin.get(f"{CHECKS}/{made['id']}"))
    assert now["agent_id"] == str(other.id if moves else agent.id)
    assert (now["script_ref"], now["script_params"]) == ("dash", PARAMS)


# ── Try on the edit form ──────────────────────────────────────────────────


@pytest.mark.parametrize("typed", [{"script_ref": ""}, {"script_ref": "dash"}])
async def test_an_edit_that_chooses_a_shared_script_is_tried(
    db: AsyncSession, typed: dict[str, str]
) -> None:
    admin = await caller(db)
    agent = await add_agent(db, recovery_secret_hash="s")
    await _script(admin)
    made = api_body(await _check(admin, agent, script_code=OWN))
    async with await _signed_in(db, "admin") as web:
        fields = _posted((await web.get(f"/checks/{made['id']}/edit-form")).text)
        chosen = {name: typed.get(name, value) for name, value in fields}
        tried = await web.post(f"/checks/{made['id']}/test", data=chosen)
    assert tried.status_code == 200, tried.text
    assert (await db.execute(text("SELECT count(*) FROM check_runs"))).scalar() == 1


def _migration() -> Any:
    (path,) = BACKEND_ROOT.parent.glob("alembic/versions/*_shared_scripts.py")
    spec = importlib.util.spec_from_file_location("m039", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── rolled back, then upgraded again ──────────────────────────────────────


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_a_check_is_still_an_admins_to_change_after_a_rollback(
    db: AsyncSession, rolled_back: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    made = api_body(await _check(admin, agent, script_ref="dash", script_params=PARAMS))
    if rolled_back:
        # 039's own downgrade, then its upgrade.
        migration = _migration()

        def both(connection: Any) -> None:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.upgrade()

        await db.flush()
        await (await db.connection()).run_sync(both)
        for row in await db.scalars(select(Check)):
            await db.refresh(row)
    one = f"{CHECKS}/{made['id']}"
    seen = api_body(await admin.get(one))
    # Rolled back, the check runs the code it was given then.
    assert bool(seen["script_code"]) is rolled_back
    assert bool(seen["script_ref"]) is not rolled_back
    said = {
        "rename": await admin.patch(one, json={"description": "x"}),
        "disable": await admin.patch(one, json={"enabled": False}),
        "disable route": await admin.post(f"{one}/disable"),
        "clone": await admin.post(f"{one}/clone", json={"display_name": "c"}),
    }
    document = await CheckTransferCoreService.export_document(db, agent.id)
    (entry,) = [
        e for e in document.model_dump(mode="json")["checks"] if e["name"] == "dash"
    ]
    again = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [entry], True, actor_is_admin=True
    )
    assert again["errors"] == []
    assert {k: v.status_code < 300 for k, v in said.items()} == dict.fromkeys(
        said, True
    )


# ── the form drops a secret no longer let to scripts ──────────────────────


@pytest.mark.parametrize("closed", [False, True])
async def test_a_save_keeps_the_secrets_of_the_script(
    db: AsyncSession, closed: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, allow_scripts=True))
    made = await _check(
        admin, agent, script_code=CODE, script_params=PARAMS, script_secrets=["db"]
    )
    assert made.status_code == 201, made.text
    if closed:
        r = await admin.patch(
            f"{SECRETS}/{secret['id']}", json={"allow_scripts": False}
        )
        assert r.status_code == 200, r.text
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    async with await _signed_in(db, "admin") as web:
        fields = _posted((await web.get(f"/checks/{check.id}/edit-form")).text)
        changed = [(n, "noted" if n == "description" else v) for n, v in fields]
        assert await _save(web, check, "update", changed) == 200
    await db.refresh(check)
    assert check.script_secrets == ["db"]


# ── no script at all ──────────────────────────────────────────────────────


@pytest.mark.parametrize("by_import", [True, False])
async def test_no_change_leaves_a_check_with_no_script(
    db: AsyncSession, by_import: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    made = api_body(await _check(admin, agent, script_ref="dash"))
    none = {"script_code": None, "script_ref": None}
    if by_import:
        entry = {
            "name": "dash",
            "check_type": "synthetic",
            "target": "https://127.0.0.1/",
            **none,
        }
        await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, [entry], True, actor_is_admin=True
        )
    else:
        await admin.patch(f"{CHECKS}/{made['id']}", json=none)
    now = api_body(await admin.get(f"{CHECKS}/{made['id']}"))
    assert now["script_code"] or now["script_ref"]


# ── integrity: the name and the link agree ───────────────────────────────────


async def test_the_name_and_the_link_always_agree(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    await _script(admin, "two", OWN)
    made = api_body(await _check(admin, agent, script_ref="dash", script_params=PARAMS))
    one = f"{CHECKS}/{made['id']}"
    ids = {}
    for name in ("dash", "two"):
        script = await SharedScriptCRUD.hold_named(db, name)
        assert script is not None
        ids[name] = script.id
    for change in (
        {"script_ref": "two"},
        {"check_type": "http"},
        {"check_type": "synthetic", "script_ref": "dash"},
        {"script_code": OWN},
        {"script_code": OWN, "script_ref": None},
        {"script_ref": "two", "script_code": None, "script_params": None},
        {"check_type": "ping", "target": "192.0.2.5"},
        {"check_type": "synthetic", "target": "https://127.0.0.1/", "script_code": OWN},
        {"script_ref": "dash", "script_params": {}},
        {"enabled": False},
    ):
        sent = await admin.patch(one, json=change)
        row = await db.get(Check, UUID(made["id"]), populate_existing=True)
        assert row is not None
        assert sent.status_code == 200, sent.text
        assert row.script_id == (ids[row.script_ref] if row.script_ref else None)
        assert (
            "script_ref" not in (row.check_config or {})
            or row.check_type == "synthetic"
        )


# ── beside another write ────────────────────────────────────────────


async def _committed(worker_db: Any) -> tuple[UUID, UUID, UUID, UUID]:
    async with worker_db() as s:
        agents = [
            make_agent(
                agent_name=f"r1-{uuid4().hex[:6]}", features=list(AGENT_FEATURES)
            )
            for _ in range(2)
        ]
        s.add_all(agents)
        await s.flush()
        script = SharedScript(name=f"s{uuid4().hex[:8]}", script_code=CODE)
        s.add(script)
        await s.flush()
        check = Check(
            agent_id=agents[0].id,
            display_name="c",
            check_type="synthetic",
            target="https://127.0.0.1/",
            script_id=script.id,
            check_config={"script_ref": script.name},
        )
        s.add(check)
        await s.commit()
        return agents[0].id, agents[1].id, script.id, check.id


@pytest.mark.parametrize("held", ["placement", "script row"])
async def test_a_change_beside_a_long_write_is_refused_as_busy(
    worker_db: Any, held: str
) -> None:
    _, _, script_id, _ = await _committed(worker_db)
    async with worker_db() as other:
        if held == "placement":
            assert await CheckCRUD.hold_placement(other)
        else:
            # What a bulk change to this script, or an import naming it, holds to its end.
            row = await other.get_one(SharedScript, script_id)
            assert await SharedScriptCRUD.hold_named(other, row.name)
        async with worker_db() as mine:
            with pytest.raises(CheckBusyException):
                await SharedScriptCoreService.update_script(
                    mine,
                    "u",
                    script_id,
                    SharedScriptUpdate(script_code=OWN),
                    actor_is_admin=True,
                )
            await mine.rollback()
        await other.rollback()
