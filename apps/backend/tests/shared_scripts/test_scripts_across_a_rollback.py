"""Shared scripts across a rollback without the downgrade, a form left open, a bulk move,
checks placed by a selector, and parameters there and back."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate
from app.schemas.shared_script_schema import LONGEST_SCRIPT
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_SCRIPT_PARAMS
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.envelope import api_body
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from shared_scripts.test_scripts_through_other_changes import _migration
from shared_scripts.test_shared_scripts import (
    CODE,
    OWN,
    PARAMS,
    SCRIPTS,
    _check,
    _script,
)
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import CHECKS, caller, holder, make_secret, served

pytestmark = pytest.mark.integration
NEW = OWN.replace('"success"', '"failure"')


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _edited_on_the_older_server(
    db: AsyncSession,
    check_id: str,
    edited: bool,
    *,
    starts: bool = True,
    **columns: str,
) -> None:
    """What an earlier release writes, which knows no script_id and keeps the name in the
    settings; then this one starts."""
    await db.flush()
    if edited:
        for column, value in columns.items():
            await db.execute(
                update(Check).where(Check.id == UUID(check_id)).values({column: value})
            )
    if starts:
        await SharedScriptCoreService.settle_links(db)
    db.expire_all()


# ── rolled back without the downgrade ────────────────────────────────────


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("what", ["runs", "says one", "clone", "export-import"])
async def test_rolled_back_without_downgrade(
    db: AsyncSession, edited: bool, what: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    made = api_body(await _check(admin, agent, script_ref="dash", script_params=PARAMS))
    await _edited_on_the_older_server(db, made["id"], edited, script_code=NEW)
    agent = await db.get_one(Agent, UUID(made["agent_id"]))
    if what == "runs":
        assert (await served(db, agent))["script_code"] == (NEW if edited else CODE)
    elif what == "says one":
        seen = api_body(await admin.get(f"{CHECKS}/{made['id']}"))
        assert bool(seen["script_code"]) != bool(seen["script_ref"]), seen
    elif what == "clone":
        r = await admin.post(f"{CHECKS}/{made['id']}/clone", json={"display_name": "c"})
        assert r.status_code == 201, r.text
    else:
        doc = await CheckTransferCoreService.export_document(db, agent.id)
        entries = doc.model_dump(mode="json")["checks"]
        again = await CheckTransferCoreService.bulk_import_checks(
            db, agent.id, entries, True, actor_is_admin=True
        )
        assert again["errors"] == []


@pytest.mark.parametrize("edited", [False, True])
async def test_retyped_on_the_older_server_frees_the_script(
    db: AsyncSession, edited: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    script = api_body(await _script(admin))
    made = api_body(await _check(admin, agent, script_ref="dash"))
    if edited:
        await _edited_on_the_older_server(db, made["id"], True, check_type="http")
        # Any edit on the new server too.
        r = await admin.patch(f"{CHECKS}/{made['id']}", json={"interval_seconds": 77})
    else:
        r = await admin.patch(f"{CHECKS}/{made['id']}", json={"check_type": "http"})
    assert r.status_code == 200, r.text
    gone = await admin.delete(f"{SCRIPTS}/{script['id']}")
    assert gone.status_code in (200, 204), gone.text


# ── the script's form, open while another change lands ───────────────────


@pytest.mark.parametrize("changed_meanwhile", [False, True])
async def test_a_stale_script_form_does_not_undo_a_fix(
    db: AsyncSession, changed_meanwhile: bool
) -> None:
    admin = await caller(db)
    script = api_body(await _script(admin))
    one = f"{SCRIPTS}/{script['id']}"
    fixed = CODE + "  # fixed"
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/settings/scripts/{script['id']}/edit")
        fields = dict(_posted(page.text))
        if changed_meanwhile:
            r = await admin.patch(one, json={"script_code": fixed})
            assert r.status_code == 200
        await web.post(
            f"/settings/scripts/{script['id']}",
            data=fields | {"description": "what it does"},
            headers={"HX-Request": "true"},
        )
    now = api_body(await admin.get(one))
    if changed_meanwhile:
        assert now["script_code"] == fixed
    else:
        assert now["description"] == "what it does"


@pytest.mark.parametrize(
    "description", [None, "", "  spaced  ", "é漢 \r\n two", "None"]
)
@pytest.mark.parametrize(
    "code",
    [
        CODE.replace("\n", "\r\n"),
        "\n\n" + CODE + "  \n\n   ",
        CODE + "  # é漢 <b>&amp;</textarea>",
        (CODE + "\n" + "# filler line 0123456789\n" * 8_000)[: LONGEST_SCRIPT - 9],
    ],
    ids=["crlf", "blank-ends", "non-ascii", "longest"],
)
async def test_a_form_of_any_script_saves(
    db: AsyncSession, code: str, description: str | None
) -> None:
    admin = await caller(db)
    sent = {"name": "f", "script_code": code, "description": description}
    made = await admin.post(SCRIPTS, json=sent)
    assert made.status_code == 201, made.text
    url = f"/settings/scripts/{api_body(made)['id']}"
    async with await _signed_in(db, "admin") as web:
        for n in range(2):
            fields = dict(_posted((await web.get(f"{url}/edit")).text))
            typed = fields["script_code"].replace("\r\n", "\n") + f"# {n}"
            fields["script_code"] = typed.replace("\n", "\r\n")
            saved = await web.post(url, data=fields, headers={"HX-Request": "true"})
            assert saved.status_code < 300, saved.text[:300]
    longer = {"name": "g", "script_code": "#" * (LONGEST_SCRIPT + 1)}
    assert (await admin.post(SCRIPTS, json=longer)).status_code == 422


# ── bulk move with a script ──────────────────────────────────────────────


@pytest.mark.parametrize("move", [False, True])
async def test_bulk_change_of_secrets_judged_on_what_it_will_have(
    db: AsyncSession, move: bool
) -> None:
    admin, a, b = await caller(db), await holder(db), await holder(db, "b")
    for name, on in (("one", a), ("two", b)):
        r = await make_secret(admin, on, name=name, allow_scripts=True)
        assert r.status_code == 201, r.text
    made = api_body(await _check(admin, a, script_code=CODE, script_secrets=["one"]))
    out = await CheckCoreService.bulk_modify(
        db,
        [UUID(made["id"])],
        CheckUpdate(script_secrets=["two"] if move else ["one"]),
        new_agent_id=b.id if move else None,
        actor_is_admin=True,
    )
    assert out["errors"] == []


@pytest.mark.parametrize("move", [False, True])
async def test_bulk_move_to_older_agent_with_a_plain_script(
    db: AsyncSession, move: bool
) -> None:
    admin, a = await caller(db), await holder(db)
    old = await holder(db, "old")
    old.features = [f for f in AGENT_FEATURES if f != FEATURE_SCRIPT_PARAMS]
    await db.flush()
    await _script(admin)
    made = api_body(await _check(admin, a, script_ref="dash"))
    out = await CheckCoreService.bulk_modify(
        db,
        [UUID(made["id"])],
        CheckUpdate(script_code=OWN),
        new_agent_id=old.id if move else None,
        actor_is_admin=True,
    )
    assert out["errors"] == []


async def test_a_failed_bulk_move_leaves_nothing_half_done(db: AsyncSession) -> None:
    admin, a, b = await caller(db), await holder(db), await holder(db, "b")
    b_id = b.id
    await _script(admin)
    r = await make_secret(admin, a, name="one", allow_scripts=True)
    assert r.status_code == 201, r.text
    ids = []
    for n in range(3):
        c = await _check(admin, a, display_name=f"c{n}", script_code=OWN)
        ids.append(UUID(api_body(c)["id"]))
    before = [dict(api_body(await admin.get(f"{CHECKS}/{i}"))) for i in ids]
    out = await CheckCoreService.bulk_modify(
        db,
        ids,
        CheckUpdate(script_ref="dash", script_secrets=["one"], tags=["t"]),
        new_agent_id=b_id,
        actor_is_admin=True,
    )
    assert out["success_count"] == 0 and len(out["errors"]) == 3, out
    await db.flush()
    db.expire_all()
    after = [api_body(await admin.get(f"{CHECKS}/{i}")) for i in ids]
    assert after == before
    out = await CheckCoreService.bulk_modify(
        db,
        ids,
        CheckUpdate(script_ref="dash", tags=["t"]),
        new_agent_id=b_id,
        actor_is_admin=True,
    )
    assert out["success_count"] == 3, out
    db.expire_all()
    for i in ids:
        row = await db.get_one(Check, i)
        assert (row.agent_id, row.script_ref, row.tags, row.script_code) == (
            b_id,
            "dash",
            ["t"],
            None,
        )


# ── counts ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
async def test_counts_and_stamps_of_a_placed_check(db: AsyncSession, mode: str) -> None:
    admin, owner = await caller(db), await holder(db, "owner")
    one = await holder(db, "one", tags=["x"])
    two = await holder(db, "two", tags=["x"])
    three = await holder(db, "three", tags=["y"])
    script = api_body(await _script(admin))
    r = await _check(
        admin,
        owner,
        script_ref="dash",
        assignment_mode=mode,
        agent_selector={"tags": ["x"]},
    )
    assert r.status_code == 201, r.text
    ids = {n: a.id for n, a in (("1", one), ("2", two), ("3", three))}
    for a in (owner, one, two, three):
        a.checks_updated_at = None
    await db.flush()
    said = api_body(
        await admin.patch(
            f"{SCRIPTS}/{script['id']}", json={"script_code": CODE + " # 2"}
        )
    )
    assert (said["check_count"], said["agent_count"]) == (1, 2)
    db.expire_all()
    stamped = {
        n: (await db.get_one(Agent, i)).checks_updated_at is not None
        for n, i in ids.items()
    }
    assert stamped == {"1": True, "2": True, "3": False}


# ── script_params there and back ─────────────────────────────────────────

ODD = {
    "secrets": {"login": "x"},
    "": None,
    "deep": [{"a": [None, True, 1.5, -0.0, 10**20, "é漢😀\n\t\"'<b>"]}],
    "empty": {"o": {}, "l": [], "s": ""},
}


@pytest.mark.parametrize("by", ["api", "mcp", "web"])
async def test_params_come_back_as_sent(db: AsyncSession, by: str) -> None:
    admin, agent = await caller(db), await holder(db)
    made = api_body(await _check(admin, agent, script_code=CODE, script_params=PARAMS))
    if by == "api":
        r = await admin.patch(f"{CHECKS}/{made['id']}", json={"script_params": ODD})
        assert r.status_code == 200, r.text
    elif by == "mcp":
        _, token = await user_with_token(db, "admin", ["*"])
        async with mcp_http() as http:
            await McpCaller(http, token).ok(
                "update_check", check_id=made["id"], changes={"script_params": ODD}
            )
    row = await db.get_one(Check, UUID(made["id"]))
    async with await _signed_in(db, "admin") as web:
        if by == "web":
            page = (await web.get(f"/checks/{row.id}/edit-form")).text
            fields = [
                (n, json.dumps(ODD) if n == "script_params" else v)
                for n, v in _posted(page)
            ]
            assert await _save(web, row, "update", fields) == 200
        # And a save of the form as it opens changes nothing.
        page = (await web.get(f"/checks/{row.id}/edit-form")).text
        assert await _save(web, row, "update", _posted(page)) == 200
    assert api_body(await admin.get(f"{CHECKS}/{made['id']}"))["script_params"] == ODD
    agent_id = agent.id
    db.expire_all()
    agent = await db.get_one(Agent, agent_id)
    assert (await served(db, agent))["script_params"] == ODD


@pytest.mark.parametrize(
    "typed",
    [
        '{"a": 1}',
        '{"a": NaN}',
        '{"a": 1e999}',
        '{"a": "\\u0000"}',
        '{"a": "\\ud800"}',
        "[1]",
        '"x"',
        "{",
        '{"a": ' + "[" * 100 + "]" * 100 + "}",
        '{"a": ' + "[" * 200_000 + "]" * 200_000 + "}",
        '{"a": ' + "9" * 5000 + "}",
        json.dumps({"a": "é" * 20_000}),
    ],
    ids=lambda t: t[:18],
)
async def test_no_typed_params_break_the_form(db: AsyncSession, typed: str) -> None:
    admin, agent = await caller(db), await holder(db)
    made = api_body(await _check(admin, agent, script_code=CODE))
    row = await db.get_one(Check, UUID(made["id"]))
    async with await _signed_in(db, "admin") as web:
        page = (await web.get(f"/checks/{row.id}/edit-form")).text
        fields = [(n, typed if n == "script_params" else v) for n, v in _posted(page)]
        code = await _save(web, row, "update", fields)
    assert code == (200 if typed == '{"a": 1}' else 400)


async def test_a_viewer_lists_no_scripts(db: AsyncSession) -> None:
    admin, viewer = await caller(db), await caller(db, "viewer")
    editor = await caller(db, "editor")
    await _script(admin)
    assert (await viewer.get(SCRIPTS)).status_code == 403
    assert (await editor.get(SCRIPTS)).status_code == 200


@pytest.mark.parametrize("edited", [False, True])
async def test_a_late_downgrade_keeps_the_script_given_on_the_older_server(
    db: AsyncSession, edited: bool
) -> None:

    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    made = api_body(await _check(admin, agent, script_ref="dash"))
    # Rolled back again before this release starts.
    await _edited_on_the_older_server(
        db, made["id"], edited, starts=False, script_code=NEW
    )

    def down(connection: Any) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            _migration().downgrade()

    await (await db.connection()).run_sync(down)
    now = await db.scalar(text("SELECT script_code FROM checks"))
    assert now == (NEW if edited else CODE)


async def test_an_import_naming_a_script_there_is_none_of(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    await _script(admin)
    entries = [
        {
            "name": name,
            "check_type": "synthetic",
            "target": "https://127.0.0.1/",
            "script_ref": ref,
        }
        for name, ref in (("a", "gone"), ("b", "dash"))
    ]
    out = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, entries, True, actor_is_admin=True
    )
    assert out["created"] == 1, out
    assert [e["check"] for e in out["errors"]] == ["a"], out
    assert "gone" in out["errors"][0]["error"]
