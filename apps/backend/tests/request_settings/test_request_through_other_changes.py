"""What a change of type, a clone, an import and an editor do to a check's request: no
setting goes to a type that has none, and no credential to an address its owner did not
name."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.shared.agent_protocol import AGENT_FEATURES, FEATURE_REQUEST, FEATURE_TCP_TLS
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from fixtures.envelope import api_body
from fixtures.factories import make_check
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from request_settings.test_request_settings import SENT, URL, _create
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    SECRETS,
    VALUE,
    caller,
    holder,
    make_secret,
    served,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


OLD = tuple(f for f in AGENT_FEATURES if f not in (FEATURE_REQUEST, FEATURE_TCP_TLS))
JSON = {"json_path": "a", "expected_value": "b"}
TYPES: dict[str, dict[str, Any]] = {
    "http": {
        "target": URL,
        "keep_failed_answer": True,
        "accepted_statuses": ["2xx"],
        **SENT,
    },
    "json": {"target": URL, "keep_failed_answer": True, **JSON, **SENT},
    "tcp": {"target": "192.0.2.5", "port": 443, "tls": True},
    "ping": {"target": "192.0.2.5"},
}
BARE: dict[str, dict[str, Any]] = {
    "http": {"target": URL},
    "json": {"target": URL, **JSON},
    "tcp": {"target": "192.0.2.5", "port": 443},
    "ping": {"target": "192.0.2.5"},
}
OWN = {
    "http": {
        "headers",
        "body",
        "connect_to",
        "keep_failed_answer",
        "accepted_statuses",
    },
    "json": {
        "headers",
        "body",
        "connect_to",
        "keep_failed_answer",
        "accepted_statuses",
    },
    "tcp": {"tls"},
    "ping": set(),
}
PAIRS = [(a, b) for a in TYPES for b in TYPES if a != b]


async def _whole(db: AsyncSession, kind: str) -> tuple[Any, Any, str]:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = await editor.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "c",
            "check_type": kind,
            **TYPES[kind],
        },
    )
    assert made.status_code == 201, made.text
    return editor, agent, f"{CHECKS}/{api_body(made)['id']}"


def _leaks(seen: dict[str, Any], kind: str) -> dict[str, Any]:
    every = set().union(*OWN.values())
    return {f: seen[f] for f in every - OWN[kind] if seen.get(f)}


@pytest.mark.parametrize(("source", "to"), PAIRS)
async def test_clone_to_another_type(db: AsyncSession, source: str, to: str) -> None:
    editor, _, one = await _whole(db, source)
    done = await editor.post(
        f"{one}/clone", json={"display_name": "d", "check_type": to, **BARE[to]}
    )
    assert done.status_code == 201, done.text
    assert not _leaks(api_body(done), to)


@pytest.mark.parametrize(("source", "to"), PAIRS)
async def test_retype(db: AsyncSession, source: str, to: str) -> None:
    editor, agent, one = await _whole(db, source)
    done = await editor.patch(one, json={"check_type": to, **BARE[to]})
    assert done.status_code == 200, done.text
    assert not _leaks(api_body(done), to)
    assert not _leaks(await served(db, agent), to)


@pytest.mark.parametrize(("source", "to"), PAIRS)
async def test_import_over_another_type(db: AsyncSession, source: str, to: str) -> None:
    _, agent, one = await _whole(db, source)
    entry = {"name": "c", "check_type": to, "interval": 60, **BARE[to]}
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [entry], True, actor_is_admin=True
    )
    assert (done["updated"], done["errors"]) == (1, [])
    assert not _leaks(await served(db, agent), to)


@pytest.mark.parametrize("target", [URL, "https://elsewhere.example.test/"])
async def test_an_import_sends_no_kept_credential_to_another_host(
    db: AsyncSession, target: str
) -> None:
    """The file holds no credential; whoever wrote the new address never had it."""
    admin, agent = await caller(db), await holder(db)
    made = await _create(
        admin, agent, headers={"Authorization": "Bearer literal-credential"}
    )
    assert made.status_code == 201
    (entry,) = api_body(
        await admin.get(f"/api/v1/admin/agents/{agent.id}/checks/export")
    )["checks"]
    assert "literal-credential" not in str(entry)
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [{**entry, "target": target}], True, actor_is_admin=True
    )
    check = await served(db, agent)
    assert check["target"] == URL
    assert check["headers"] == {"Authorization": "Bearer literal-credential"}
    if target != URL:
        assert "write the value into the entry" in done["errors"][0]["error"]
        assert "literal-credential" not in str(done)


@pytest.mark.parametrize(
    "by", ["clone", "clone-elsewhere", "method", "retype", "verify", "status", "body"]
)
async def test_an_editor_and_a_closed_secret(db: AsyncSession, by: str) -> None:
    admin, editor, agent = (
        await caller(db),
        await caller(db, "editor"),
        await holder(db),
    )
    await make_secret(admin, agent, origins=["https://api.example.test"])
    made = await _create(admin, agent, headers={"X-T": "{{secret:db}}"})
    assert made.status_code == 201, made.text
    one = f"{CHECKS}/{api_body(made)['id']}"
    done = await {
        "clone": lambda: editor.post(f"{one}/clone", json={"display_name": "d"}),
        "clone-elsewhere": lambda: editor.post(
            f"{one}/clone", json={"display_name": "d", "target": f"{URL}/echo"}
        ),
        "method": lambda: editor.patch(one, json={"http_method": "DELETE"}),
        "retype": lambda: editor.patch(one, json={"check_type": "json", **JSON}),
        "verify": lambda: editor.patch(one, json={"verify_ssl": False}),
        "status": lambda: editor.patch(one, json={"expected_status": 500}),
        "body": lambda: editor.patch(
            one, json={"body": "{{secret:db}}", "http_method": "POST"}
        ),
    }[by]()
    assert done.status_code == 403
    assert VALUE not in done.text


async def test_the_audit_keeps_no_part_of_a_body_sent_as_an_object(
    db: AsyncSession,
) -> None:
    agent = await holder(db)
    _, token = await user_with_token(db, "admin", ["*"])
    odd: list[dict[str, Any]] = [
        {"body": {"note": "hunter2-in-body"}},
        {"headers": ["X-A: hunter2-in-body"]},
        {"headers": '{"X-A": "hunter2-in-body"}'},
        {"headers": {"X-A": {"deep": "hunter2-in-body"}}},
        {"headers": {"X-A\n: hunter2-in-body": "1"}},
        {"body": "hunter2-in-body", "http_method": "GET"},
        {"connect_to": "user:hunter2-in-body@192.0.2.5:443"},
    ]
    leaked = []
    async with mcp_http() as http:
        mcp = McpCaller(http, token)
        for each in odd:
            await mcp.call(
                "create_check",
                agent_id=str(agent.id),
                display_name="api",
                check_type="http",
                target=URL,
                **each,
            )
            row = (
                await db.scalars(
                    select(MCPToolCall).order_by(MCPToolCall.created_at.desc())
                )
            ).first()
            assert row is not None
            if "hunter2" in str(row.arguments) + str(row.error_message):
                leaked.append((each, row.arguments, row.error_message))
    assert not leaked


async def test_a_leaked_secret_is_rotated_after_a_script_arrived(
    db: AsyncSession,
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(
        await make_secret(admin, agent, origins=["https://api.example.test"])
    )
    db.add(
        make_check(
            agent_id=agent.id,
            display_name="s",
            check_type="synthetic",
            script_code='async def run_check(page):\n    return {"status": "success"}',
        )
    )
    await db.flush()
    done = await admin.patch(
        f"{SECRETS}/{secret['id']}", json={"secret_value": "another-value-9"}
    )
    assert done.status_code == 200


async def test_two_cookie_lines_in_the_form_stay_two_cookies(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    made = await _create(admin, agent, headers={"Cookie": "a=1"})
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    typed = {"headers": "Cookie: a=1\r\nCookie: b=2\r\nX-A: 1\r\nX-A: 2"}
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        fields = [(n, typed.get(n, v)) for n, v in _posted(page.text)]
        assert await _save(web, check, "update", fields) == 200
    await db.refresh(check)
    assert check.headers == {"Cookie": "a=1; b=2", "X-A": "1, 2"}


@pytest.mark.parametrize(
    "slip",
    [
        {"target": "http://user:pa55-plain@192.0.2.5:443/"},
        {"connect_to": "http://user:pa55-plain@192.0.2.5:443"},
        {"connect_to": "user:pa55-plain@192.0.2.5:443"},
        {"headers": {"X-Api-Key": "pa55-plain"}},
        {"headers": {"X-Api-Key: pa55-plain": ""}},
        {"headers": {"X-Api-Key=pa55-plain": "1"}},
    ],
    ids=[
        "target",
        "connect_to-url",
        "connect_to",
        "header",
        "header-in-name",
        "header-=",
    ],
)
async def test_the_audit_hides_a_slip(db: AsyncSession, slip: dict[str, Any]) -> None:
    agent = await holder(db)
    _, token = await user_with_token(db, "editor", ["*"])
    async with mcp_http() as http:
        await McpCaller(http, token).call(
            "create_check",
            **{
                "agent_id": str(agent.id),
                "display_name": "api",
                "check_type": "http",
                "target": URL,
                **slip,
            },
        )
    (row,) = (await db.scalars(select(MCPToolCall))).all()
    assert "pa55-plain" not in str(row.arguments) + str(row.error_message)


@pytest.mark.parametrize(
    "moved", [{}, {"connect_to": "192.0.2.66:443"}, {"verify_ssl": False}]
)
async def test_an_import_moves_no_kept_credential(
    db: AsyncSession, moved: dict[str, Any]
) -> None:
    admin, agent = await caller(db), await holder(db)
    made = await _create(
        admin,
        agent,
        http_method="POST",
        body="private-body",
        headers={"Authorization": "Bearer literal-credential"},
    )
    assert made.status_code == 201
    (entry,) = api_body(
        await admin.get(f"/api/v1/admin/agents/{agent.id}/checks/export")
    )["checks"]
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [{**entry, **moved}], True, actor_is_admin=True
    )
    check = await served(db, agent)
    assert (check["connect_to"], check["body"]) == (None, "private-body")
    assert bool(done["errors"]) is bool(moved), done


async def test_a_dirty_row_revives_nothing(db: AsyncSession) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = await editor.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "p",
            "check_type": "ping",
            "target": "192.0.2.5",
        },
    )
    check = await db.get(Check, UUID(api_body(made)["id"]))
    assert check is not None
    check.check_config = {
        **(check.check_config or {}),
        "headers": {"X-A": "stale"},
        "connect_to": "192.0.2.9:80",
        "tls": True,
        "body": "stale",
    }
    await db.flush()
    seen = await served(db, agent, OLD)
    assert (seen["headers"], seen["connect_to"], seen["tls"]) == (None, None, None)
    done = await editor.patch(
        f"{CHECKS}/{check.id}", json={"check_type": "http", "target": URL}
    )
    assert done.status_code == 200, done.text
    assert "stale" not in done.text
    assert "192.0.2.9" not in done.text
    assert "stale" not in str(await served(db, agent, OLD))


@pytest.mark.parametrize(
    ("kind", "fields"),
    [
        ("http", {"target": URL, **SENT}),
        ("tcp", {"target": "192.0.2.5", "port": 443, "tls": True}),
    ],
)
async def test_an_old_agent_is_served_none_and_a_run_is_refused(
    db: AsyncSession, kind: str, fields: dict[str, Any]
) -> None:
    editor, agent = await caller(db, "editor"), await holder(db)
    made = await editor.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "p",
            "check_type": kind,
            **fields,
        },
    )
    assert made.status_code == 201, made.text
    agent.features = list(OLD)
    await db.flush()
    with pytest.raises(ValueError, match="not enough values"):
        await served(db, agent, OLD)
    ran = await editor.post(f"{CHECKS}/{api_body(made)['id']}/run")
    assert ran.status_code == 422
    assert "update it" in ran.text
